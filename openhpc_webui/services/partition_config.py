import re
import os
import stat
import subprocess
import tempfile
from typing import List, Dict, Optional
from pathlib import Path

from ..config import slurm_config_file
from ..audit import structured_print as print
from .env_store import file_transaction_lock
from .integration_timeout import bounded_timeout_seconds


class PartitionConfigManager:
    """Slurm 分区配置文件管理器"""

    _KNOWN_KEYS = frozenset({
        "partitionname",
        "nodes",
        "default",
        "state",
        "allowgroups",
        "maxtime",
    })
    _EXTRA_TOKEN_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*=\S+$")

    def __init__(self, config_file: Optional[str] = None):
        self.config_file = config_file or slurm_config_file("partition.conf")

    @classmethod
    def normalize_extra_params(cls, extra_params: Optional[str]) -> Optional[List[str]]:
        """Validate and normalize unparsed Slurm partition Key=Value tokens."""
        if extra_params is None:
            return None
        text = str(extra_params).strip()
        if not text:
            return []
        if "#" in text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ValueError("自定义参数不能包含换行、控制字符或 # 注释符号")
        tokens: List[str] = []
        seen_keys = set()
        for token in text.split():
            if not cls._EXTRA_TOKEN_PATTERN.fullmatch(token):
                raise ValueError(f"自定义参数格式无效，需为 Key=Value 形式：{token}")
            key_lower = token.partition("=")[0].lower()
            if key_lower in cls._KNOWN_KEYS:
                raise ValueError(
                    f"自定义参数不能包含已在表单中管理的字段：{token.partition('=')[0]}"
                )
            if key_lower in seen_keys:
                raise ValueError(f"自定义参数存在重复键：{token.partition('=')[0]}")
            seen_keys.add(key_lower)
            tokens.append(token)
        return tokens

    def read_partitions(self) -> List[Dict]:
        """读取配置文件中的所有分区"""
        try:
            with open(self.config_file, 'r') as f:
                content = f.read()

            partitions = []
            # 匹配每一行分区配置
            lines = content.strip().split('\n')

            for line in lines:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue

                partition = self._parse_partition_line(line)
                if partition:
                    partitions.append(partition)

            return partitions
        except FileNotFoundError:
            print(f"配置文件不存在: {self.config_file}")
            return []
        except Exception as e:
            print(f"读取配置文件失败: {e}")
            return []

    def _parse_partition_line(self, line: str) -> Optional[Dict]:
        """解析一行分区配置"""
        try:
            # 提取配置项
            partition = {}
            raw_line = line
            line = line.split("#", 1)[0]

            # 提取 PartitionName
            name_match = re.search(r'PartitionName=(\S+)', line)
            if name_match:
                partition['name'] = name_match.group(1)
            else:
                return None

            # 提取 Nodes
            nodes_match = re.search(r'Nodes=(\S+)', line)
            if nodes_match:
                partition['nodes'] = nodes_match.group(1)

            # 提取 Default
            default_match = re.search(r'Default=(YES|NO)', line)
            partition['default'] = default_match.group(1) == 'YES' if default_match else False

            # 提取 State
            state_match = re.search(r'State=(\S+)', line)
            partition['state'] = state_match.group(1) if state_match else 'UP'

            # 提取 AllowGroups
            groups_match = re.search(r'AllowGroups=(\S+)', line)
            partition['allow_groups'] = groups_match.group(1) if groups_match else ''

            # 提取 MaxTime
            maxtime_match = re.search(r'MaxTime=(\S+)', line)
            partition['max_time'] = maxtime_match.group(1) if maxtime_match else ''

            # 提取所有未解析的额外参数（保留原有顺序）
            extra_tokens = [
                token
                for token in line.strip().split()
                if "=" in token and token.partition("=")[0].lower() not in self._KNOWN_KEYS
            ]
            partition['extra_params'] = ' '.join(extra_tokens)

            # 保存原始配置行（用于其他未解析的参数）
            partition['raw_line'] = raw_line

            return partition
        except Exception as e:
            print(f"解析分区配置失败: {line}, 错误: {e}")
            return None

    def get_partition(self, name: str) -> Optional[Dict]:
        """获取单个分区配置"""
        partitions = self.read_partitions()
        for partition in partitions:
            if partition['name'] == name:
                return partition
        return None

    def add_partition(self, name: str, nodes: str, **kwargs) -> bool:
        """添加新分区"""
        with file_transaction_lock(Path(self.config_file)):
            try:
                # 检查分区是否已存在
                existing = self.get_partition(name)
                if existing:
                    print(f"分区 {name} 已存在")
                    return False

                config_path = Path(self.config_file)
                config_existed = config_path.exists()
                original_bytes = config_path.read_bytes() if config_existed else None
                original_mode = stat.S_IMODE(config_path.stat().st_mode) if config_existed else None
                original_lines = self._read_config_lines() if config_existed else []
                # 构建配置行并原子写入
                config_line = self._build_config_line(name, nodes, **kwargs)
                updated_lines = list(original_lines)
                if updated_lines and not updated_lines[-1].endswith("\n"):
                    updated_lines[-1] += "\n"
                updated_lines.append(config_line + "\n")
                if not self._replace_config_lines(updated_lines):
                    return False

                # 重新加载 Slurm 配置
                if self._reconfigure_slurm():
                    return True

                if self._restore_config(original_bytes, original_mode):
                    print(f"添加分区 {name} 后重载失败，已回滚配置文件")
                else:
                    print(f"严重警告: 添加分区 {name} 后重载和配置回滚均失败")
                return False
            except Exception as e:
                print(f"添加分区失败: {e}")
                return False

    def update_partition(self, name: str, **kwargs) -> bool:
        """更新分区配置"""
        with file_transaction_lock(Path(self.config_file)):
            try:
                lines = self._read_config_lines()
                target_index = self._find_line_index(lines, name)
                if target_index is None:
                    print(f"分区 {name} 不存在")
                    return False

                default = kwargs.get("default")
                updates = {
                    "Nodes": kwargs.get("nodes"),
                    "State": kwargs.get("state"),
                    "Default": None if default is None else "YES" if default else "NO",
                    "AllowGroups": kwargs.get("allow_groups"),
                    "MaxTime": kwargs.get("max_time"),
                }
                lines[target_index] = self._update_config_line(
                    lines[target_index],
                    updates,
                    extra_params=kwargs.get("extra_params"),
                )
                return self._write_config_lines(lines)
            except Exception as e:
                print(f"更新分区失败: {e}")
                return False

    def delete_partition(self, name: str) -> bool:
        """删除分区"""
        with file_transaction_lock(Path(self.config_file)):
            try:
                lines = self._read_config_lines()
                target_index = self._find_line_index(lines, name)
                if target_index is None:
                    print(f"分区 {name} 不存在")
                    return False

                del lines[target_index]
                return self._write_config_lines(lines)
            except Exception as e:
                print(f"删除分区失败: {e}")
                return False

    def _build_config_line(self, name: str, nodes: str, **kwargs) -> str:
        """构建分区配置行"""
        parts = [f"PartitionName={name}"]
        parts.append(f"Nodes={nodes}")

        # 添加可选参数
        default = kwargs.get('default', False)
        parts.append(f"Default={'YES' if default else 'NO'}")

        state = kwargs.get('state', 'UP')
        parts.append(f"State={state}")

        if kwargs.get('allow_groups'):
            parts.append(f"AllowGroups={kwargs['allow_groups']}")

        if kwargs.get('max_time'):
            parts.append(f"MaxTime={kwargs['max_time']}")

        extra_tokens = self.normalize_extra_params(kwargs.get('extra_params'))
        if extra_tokens:
            parts.extend(extra_tokens)

        return ' '.join(parts)

    def _read_config_lines(self) -> List[str]:
        with open(self.config_file, "r", encoding="utf-8") as config:
            return config.readlines()

    def _find_line_index(self, lines: List[str], name: str) -> Optional[int]:
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            partition = self._parse_partition_line(stripped)
            if partition and partition["name"] == name:
                return index
        return None

    @classmethod
    def _update_config_line(
        cls,
        line: str,
        updates: Dict[str, object],
        extra_params: Optional[str] = None,
    ) -> str:
        ending = "\n" if line.endswith("\n") else ""
        body = line[:-1] if ending else line
        body, marker, comment = body.partition("#")
        for key, value in updates.items():
            if value is None:
                continue
            if any(char.isspace() for char in str(value)):
                raise ValueError(f"{key} 不能包含空白字符")
            pattern = rf"(?<!\S){re.escape(key)}=\S+"
            replacement = f"{key}={value}" if str(value) else ""
            if re.search(pattern, body):
                body = re.sub(pattern, replacement, body, count=1)
            elif replacement:
                body = f"{body.rstrip()} {replacement}"
            body = re.sub(r"[ \t]{2,}", " ", body).rstrip()

        if extra_params is not None:
            extra_tokens = cls.normalize_extra_params(extra_params) or []
            known_tokens = [
                token
                for token in body.strip().split()
                if "=" not in token or token.partition("=")[0].lower() in cls._KNOWN_KEYS
            ]
            body = " ".join(known_tokens + extra_tokens)

        if marker:
            body = body.rstrip() + " #" + comment
        return body + ending

    def _replace_config_lines(self, lines, mode=None) -> bool:
        """原子替换配置文件内容，保留原始字节与权限供回滚使用。"""
        temp_path = None
        try:
            config_path = Path(self.config_file)
            if mode is None:
                mode = stat.S_IMODE(config_path.stat().st_mode) if config_path.exists() else 0o644
            content = lines if isinstance(lines, bytes) else "".join(lines).encode("utf-8")
            with tempfile.NamedTemporaryFile(
                "wb",
                dir=str(config_path.parent),
                prefix=f".{config_path.name}.",
                delete=False,
            ) as temp_file:
                temp_path = temp_file.name
                temp_file.write(content)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.chmod(temp_path, mode)
            os.replace(temp_path, config_path)
            return True
        except Exception as e:
            print(f"写入配置文件失败: {e}")
            return False
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    def _restore_config(self, original_bytes: Optional[bytes], original_mode: Optional[int]) -> bool:
        if original_bytes is not None:
            return self._replace_config_lines(original_bytes, mode=original_mode)
        try:
            Path(self.config_file).unlink(missing_ok=True)
            return True
        except OSError as exc:
            print(f"删除新增分区配置文件失败: {exc}")
            return False

    def _write_config_lines(self, lines: List[str]) -> bool:
        """写回文件并重载；重载失败则恢复原文件。"""
        config_path = Path(self.config_file)
        try:
            original_bytes = config_path.read_bytes()
            original_mode = stat.S_IMODE(config_path.stat().st_mode)
        except OSError as exc:
            print(f"读取原分区配置文件失败: {exc}")
            return False
        if not self._replace_config_lines(lines):
            return False
        if self._reconfigure_slurm():
            print(f"分区配置文件已更新: {self.config_file}")
            return True
        if self._restore_config(original_bytes, original_mode):
            print("分区配置重载失败，已回滚配置文件")
        else:
            print("严重警告: 分区配置重载和配置回滚均失败")
        return False

    def _reconfigure_slurm(self) -> bool:
        """重新加载 Slurm 配置"""
        try:
            # 使用 scontrol reconfigure 重新加载配置
            result = subprocess.run(
                ['scontrol', 'reconfigure'],
                capture_output=True,
                text=True,
                timeout=bounded_timeout_seconds(
                    "SLURM_COMMAND_TIMEOUT_SECONDS", 15
                ),
            )

            if result.returncode != 0:
                print(f"重新加载 Slurm 配置失败: {result.stderr}")
                return False

            print("Slurm 配置已重新加载")
            return True
        except Exception as e:
            print(f"重新加载 Slurm 配置失败: {e}")
            return False
