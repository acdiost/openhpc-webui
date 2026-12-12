import subprocess
import re
import json
import threading
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timedelta
from typing import List, Dict, Optional
from .node_config import NodeConfigManager
from .partition_config import PartitionConfigManager
import os
from pathlib import Path
from ..audit import log_current_exception, structured_print as print
from .integration_timeout import bounded_timeout_seconds


DEFAULT_JOB_OUTPUT_MAX_BYTES = 1024 * 1024
MAX_JOB_OUTPUT_MAX_BYTES = 16 * 1024 * 1024
JOB_OUTPUT_READ_CHUNK_BYTES = 64 * 1024


def _configured_job_output_max_bytes() -> int:
    """Return a safe byte ceiling even when environment configuration is invalid."""
    raw_value = os.getenv(
        "JOB_OUTPUT_MAX_BYTES", str(DEFAULT_JOB_OUTPUT_MAX_BYTES)
    ).strip()
    try:
        value = int(raw_value)
    except ValueError:
        return DEFAULT_JOB_OUTPUT_MAX_BYTES
    return max(1024, min(value, MAX_JOB_OUTPUT_MAX_BYTES))


def _read_output_tail(
    output,
    file_size: int,
    max_lines: int,
    max_bytes: int,
) -> Dict:
    """Read a bounded tail without walking the file from its beginning."""
    position = file_size
    bytes_read = 0
    newline_count = 0
    chunks = []

    while position > 0 and bytes_read < max_bytes:
        read_size = min(
            JOB_OUTPUT_READ_CHUNK_BYTES,
            position,
            max_bytes - bytes_read,
        )
        position -= read_size
        output.seek(position)
        chunk = output.read(read_size)
        if not chunk:
            break
        chunks.append(chunk)
        bytes_read += len(chunk)
        newline_count += chunk.count(b"\n")
        if newline_count > max_lines:
            break

    buffered = b"".join(reversed(chunks))
    truncated_by_bytes = position > 0 and bytes_read >= max_bytes

    # A backward read normally starts in the middle of a line. Drop that
    # fragment when a following complete line exists; for a giant single line,
    # retain its bounded tail so the response remains useful.
    if position > 0 and b"\n" in buffered:
        buffered = buffered.split(b"\n", 1)[1]

    lines = buffered.splitlines(keepends=True)
    truncated_by_lines = (
        len(lines) > max_lines
        or (position > 0 and newline_count > max_lines)
    )
    if truncated_by_lines:
        lines = lines[-max_lines:]

    content_bytes = b"".join(lines)
    return {
        "content": content_bytes.decode("utf-8", errors="replace"),
        "lines_read": len(lines),
        "bytes_read": bytes_read,
        "truncated_by_lines": truncated_by_lines,
        "truncated_by_bytes": truncated_by_bytes,
    }


class SlurmServiceUnavailable(RuntimeError):
    """A Slurm command exceeded its configured execution deadline."""


def _run_slurm_command(*args, **kwargs):
    timeout = kwargs.setdefault(
        "timeout",
        bounded_timeout_seconds("SLURM_COMMAND_TIMEOUT_SECONDS", 15),
    )
    try:
        return subprocess.run(*args, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise SlurmServiceUnavailable(
            f"Slurm command timed out after {timeout} seconds"
        ) from exc


class SlurmAssociationDeleteError(RuntimeError):
    """A failed association deletion with an actionable public error."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class SlurmManager:
    """Slurm 管理器 - 处理 Slurm 分区和作业操作"""

    _tres_grant_lock = threading.Lock()
    _slurm_name_pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    _slurm_job_id_pattern = re.compile(r"^\d+(?:[_+]\d+)?$")

    def __init__(self):
        self.config_mgr = PartitionConfigManager()
        self.node_config_mgr = NodeConfigManager()

    @staticmethod
    def command_timeout_seconds() -> int:
        return bounded_timeout_seconds("SLURM_COMMAND_TIMEOUT_SECONDS", 15)

    @classmethod
    def _configured_cluster_name(cls) -> Optional[str]:
        """Return the Slurm cluster used to scope association operations."""
        cluster_name = os.getenv("SLURM_CLUSTER_NAME", "").strip()
        return cluster_name if cls._is_valid_slurm_name(cluster_name) else None

    @classmethod
    def is_valid_job_id(cls, job_id: str) -> bool:
        """Return whether a value is a single supported Slurm job identifier."""
        return bool(cls._slurm_job_id_pattern.fullmatch(job_id))

    @staticmethod
    def _partition_selector(partition: Optional[str]) -> str:
        """Render an exact partition selector, including the global association."""
        return f"partition={partition}" if partition else 'partition=""'

    @staticmethod
    def _remaining_tres_minutes(
        limit_minutes: Optional[int], used_minutes: int
    ) -> Optional[int]:
        """Preserve ``None`` as unlimited instead of reporting zero remaining."""
        if limit_minutes is None:
            return None
        return max(limit_minutes - used_minutes, 0)

    def list_partitions(self) -> List[Dict]:
        """列出所有分区 - 从配置文件读取并结合运行时状态"""
        try:
            # 从配置文件读取分区
            config_partitions = self.config_mgr.read_partitions()

            # 获取运行时状态
            runtime_status = self._get_runtime_status()

            # 合并配置和运行时状态
            partitions = []
            for partition in config_partitions:
                name = partition['name']
                runtime = runtime_status.get(name, {})

                # 安全地获取运行时状态，提供默认值
                node_state = runtime.get('node_state', 'N/A')
                nodelist = runtime.get('nodelist', partition.get('nodes', ''))
                cpus = runtime.get('cpus', 'N/A')
                total_nodes = runtime.get('total_nodes', 0)
                total_cpus = runtime.get('total_cpus', 0)

                # 确保数值类型正确
                try:
                    total_nodes = int(total_nodes) if total_nodes else 0
                except (ValueError, TypeError):
                    total_nodes = 0

                try:
                    total_cpus = int(total_cpus) if total_cpus else 0
                except (ValueError, TypeError):
                    total_cpus = 0

                merged = {
                    'name': name,
                    'nodes': partition.get('nodes', ''),
                    'default': partition.get('default', False),
                    'state': partition.get('state', 'UP'),
                    'allow_groups': partition.get('allow_groups', ''),
                    'max_time': partition.get('max_time', ''),
                    'extra_params': partition.get('extra_params', ''),
                    # 运行时状态
                    'node_state': node_state,
                    'nodelist': nodelist,
                    'cpus': cpus,
                    'total_nodes': total_nodes,
                    'total_cpus': total_cpus,
                    # 节点状态统计
                    'idle_nodes': runtime.get('idle_nodes', 0),
                    'alloc_nodes': runtime.get('alloc_nodes', 0),
                    'offline_nodes': runtime.get('offline_nodes', 0)
                }
                partitions.append(merged)

            return partitions
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"查询分区失败: {e}")
            log_current_exception("查询分区失败的调用栈")
            return []

    def _get_runtime_status(self) -> Dict[str, Dict]:
        """获取分区的运行时状态

        注意: sinfo 对同一分区可能输出多行（不同节点状态），需要聚合
        """
        # 使用字典的列表来收集同一分区的多行数据
        partition_lines = {}

        try:
            # 使用 sinfo 命令获取运行时状态
            result = _run_slurm_command(
                ['sinfo', '-o', '%P|%a|%l|%D|%T|%N|%C'],
                capture_output=True,
                text=True,
                check=True
            )

            lines = result.stdout.strip().split('\n')
            for line in lines[1:]:  # Skip header
                if not line.strip():
                    continue

                parts = line.split('|')
                if len(parts) < 7:
                    print(f"警告: sinfo 输出格式异常，字段不足: {line}")
                    continue

                try:
                    partition_name = parts[0].rstrip('*')

                    # 初始化分区记录
                    if partition_name not in partition_lines:
                        partition_lines[partition_name] = {
                            'state': parts[1].strip() if parts[1] else 'N/A',
                            'timelimit': parts[2].strip() if parts[2] else 'N/A',
                            'total_nodes': 0,
                            'node_state_counts': {},  # 记录每种状态的节点数量
                            'nodelists': [],    # 收集所有节点列表
                            'alloc_cpus': 0,
                            'idle_cpus': 0,
                            'other_cpus': 0,
                            'total_cpus': 0
                        }

                    # 累加节点数量
                    nodes_count = 0
                    if parts[3].strip().isdigit():
                        nodes_count = int(parts[3])
                    partition_lines[partition_name]['total_nodes'] += nodes_count

                    # 记录每种状态的节点数量
                    node_state = parts[4].strip() if parts[4] else 'N/A'
                    if node_state not in partition_lines[partition_name]['node_state_counts']:
                        partition_lines[partition_name]['node_state_counts'][node_state] = 0
                    partition_lines[partition_name]['node_state_counts'][node_state] += nodes_count

                    # 收集节点列表
                    nodelist = parts[5].strip() if parts[5] else ''
                    if nodelist:
                        partition_lines[partition_name]['nodelists'].append(nodelist)

                    # 解析并累加 CPU 信息 (A/I/O/T 格式)
                    cpu_str = parts[6].strip() if parts[6] else ''
                    cpu_match = re.match(r'(\d+)/(\d+)/(\d+)/(\d+)', cpu_str)
                    if cpu_match:
                        partition_lines[partition_name]['alloc_cpus'] += int(cpu_match.group(1))
                        partition_lines[partition_name]['idle_cpus'] += int(cpu_match.group(2))
                        partition_lines[partition_name]['other_cpus'] += int(cpu_match.group(3))
                        partition_lines[partition_name]['total_cpus'] += int(cpu_match.group(4))

                except SlurmServiceUnavailable:
                    raise
                except Exception as parse_error:
                    print(f"警告: 解析分区状态失败: {line}, 错误: {parse_error}")
                    continue

            # 生成最终的状态映射
            status_map = {}
            for partition_name, data in partition_lines.items():
                # 汇总节点列表
                nodelist_summary = ','.join(data['nodelists']) if data['nodelists'] else 'N/A'

                # 重构 CPU 格式字符串
                cpus_str = f"{data['alloc_cpus']}/{data['idle_cpus']}/{data['other_cpus']}/{data['total_cpus']}"

                # 计算各状态节点数量
                idle_nodes = data['node_state_counts'].get('idle', 0)
                mixed_nodes = data['node_state_counts'].get('mixed', 0)
                allocated_nodes = data['node_state_counts'].get('allocated', 0) + data['node_state_counts'].get('alloc', 0)
                down_nodes = data['node_state_counts'].get('down', 0)
                drained_nodes = data['node_state_counts'].get('drained', 0) + data['node_state_counts'].get('drain', 0) + data['node_state_counts'].get('draining', 0)
                invalid_nodes = data['node_state_counts'].get('inval', 0) + data['node_state_counts'].get('invalid', 0)

                # 已分配节点 = mixed + allocated
                alloc_nodes = mixed_nodes + allocated_nodes
                # 离线节点 = down + drained + invalid
                offline_nodes = down_nodes + drained_nodes + invalid_nodes

                # 生成节点状态字符串（用于显示徽章）
                node_state_list = []
                for state, count in data['node_state_counts'].items():
                    if count > 0:
                        node_state_list.append(state)
                node_state_summary = ','.join(node_state_list) if node_state_list else 'N/A'

                status_map[partition_name] = {
                    'state': data['state'],
                    'timelimit': data['timelimit'],
                    'total_nodes': data['total_nodes'],
                    'idle_nodes': idle_nodes,
                    'alloc_nodes': alloc_nodes,
                    'offline_nodes': offline_nodes,
                    'node_state': node_state_summary,
                    'node_state_counts': data['node_state_counts'],  # 详细的状态计数
                    'nodelist': nodelist_summary,
                    'cpus': cpus_str,
                    'total_cpus': data['total_cpus']
                }

        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取运行时状态失败: {e}")
            log_current_exception("获取运行时状态失败的调用栈")

        return status_map

    def get_partition_detail(self, partition_name: str) -> Dict:
        """获取分区详细信息"""
        try:
            result = _run_slurm_command(
                ['scontrol', 'show', 'partition', partition_name],
                capture_output=True,
                text=True,
                check=True
            )

            detail = {}
            output = result.stdout.strip()

            # Parse key=value pairs
            # Handle multi-line output
            patterns = [
                r'AllowGroups=(\S+)',
                r'MaxTime=(\S+)',
                r'TotalCPUs=(\d+)',
                r'Nodes=(\S+)',
                r'State=(\S+)',
                r'DefaultTime=(\S+)',
                r'MaxNodes=(\S+)'
            ]

            for pattern in patterns:
                match = re.search(pattern, output)
                if match:
                    key = pattern.split('=')[0].replace(r'\(', '').replace(r'\)', '')
                    detail[key] = match.group(1)

            return detail
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取分区详情失败: {e}")
            return {}

    def get_partition(self, partition_name: str) -> Optional[Dict]:
        """获取单个分区信息"""
        partitions = self.list_partitions()
        for partition in partitions:
            if partition['name'] == partition_name:
                return partition
        return None

    def create_partition(self, name: str, nodes: str, **kwargs) -> bool:
        """创建新分区 - 添加到配置文件并重新加载"""
        return self.config_mgr.add_partition(name, nodes, **kwargs)

    def update_partition(self, name: str, **kwargs) -> bool:
        """更新分区信息 - 更新配置文件并重新加载"""
        return self.config_mgr.update_partition(name, **kwargs)

    def delete_partition(self, name: str) -> bool:
        """删除分区 - 从配置文件删除并重新加载"""
        return self.config_mgr.delete_partition(name)

    def list_nodes(self) -> List[Dict]:
        """列出所有节点"""
        try:
            result = _run_slurm_command(
                ['sinfo', '-N', '-o', '%N|%T|%C|%m|%P'],
                capture_output=True,
                text=True,
                check=True
            )

            lines = result.stdout.strip().split('\n')
            if len(lines) < 2:
                return []

            nodes = []
            for line in lines[1:]:  # Skip header
                parts = line.split('|')
                if len(parts) >= 5:
                    node = {
                        'name': parts[0],
                        'state': parts[1],
                        'cpus': parts[2],
                        'memory': parts[3],
                        'partition': parts[4]
                    }
                    nodes.append(node)

            return nodes
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"查询节点失败: {e}")
            return []

    def list_jobs(self, state: Optional[str] = None, partition: Optional[str] = None) -> List[Dict]:
        """列出活动作业队列

        Args:
            state: 过滤作业状态 (RUNNING, PENDING, etc.)
            partition: 过滤分区名称
        """
        try:
            # Expand arrays so every row targets one task, never a display-only
            # expression such as 3738_[3-101%2] or the entire parent array.
            cmd = [
                'squeue', '--array', '-o',
                '%i|%j|%u|%P|%T|%D|%C|%M|%S|%N|%Q|%r',
            ]
            result = _run_slurm_command(
                cmd,
                capture_output=True,
                text=True,
                check=True
            )

            lines = result.stdout.strip().split('\n')
            if len(lines) < 2:
                return []

            jobs = []
            for line in lines[1:]:  # Skip header
                parts = line.split('|', 11)
                if len(parts) >= 10:
                    job_state = parts[4]
                    job_partition = parts[3]

                    # 应用过滤器
                    if state and job_state != state:
                        continue
                    if partition and job_partition != partition:
                        continue

                    job = {
                        'job_id': parts[0],
                        'name': parts[1],
                        'user': parts[2],
                        'partition': job_partition,
                        'state': job_state,
                        'reason': self._normalize_null(parts[11]) if len(parts) > 11 else None,
                        'nodes': parts[5],
                        'cpus': self._safe_int(parts[6]),
                        'alloc_cpus': self._safe_int(parts[6]),
                        'time': parts[7],
                        'start_time': parts[8],
                        'priority': (
                            self._safe_int(parts[10])
                            if len(parts) > 10 and parts[10].strip().isdigit()
                            else None
                        ),
                        'nodelist': self._normalize_null(parts[9]) if len(parts) > 9 else None
                    }
                    jobs.append(job)

            return jobs
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"查询作业队列失败: {e}")
            return []

    def get_job_detail(self, job_id: str) -> Optional[Dict]:
        """获取作业详细信息

        Args:
            job_id: 作业ID
        """
        if not self.is_valid_job_id(job_id):
            return None
        try:
            result = _run_slurm_command(
                ['scontrol', 'show', 'job', job_id],
                capture_output=True,
                text=True,
                check=True
            )

            output = result.stdout.strip()
            if not output or 'Invalid job id' in output:
                return None

            # 解析 key=value 格式的输出
            detail = {}
            patterns = {
                'JobId': r'JobId=(\d+)',
                'JobName': r'JobName=(\S+)',
                'UserId': r'UserId=(\S+)',
                'GroupId': r'GroupId=(\S+)',
                'Partition': r'Partition=(\S+)',
                'QOS': r'\bQOS=(\S+)',
                'JobState': r'JobState=(\S+)',
                'Priority': r'\bPriority=(\d+)',
                'RunTime': r'RunTime=(\S+)',
                'TimeLimit': r'TimeLimit=(\S+)',
                'SubmitTime': r'SubmitTime=(\S+)',
                'StartTime': r'StartTime=(\S+)',
                'EndTime': r'EndTime=(\S+)',
                'NodeList': r'^\s*NodeList=(\S+)',
                'NumNodes': r'NumNodes=(\d+)',
                'NumCPUs': r'NumCPUs=(\d+)',
                'ReqTRES': r'ReqTRES=(\S+)',
                'AllocTRES': r'AllocTRES=(\S+)',
                'WorkDir': r'WorkDir=(\S+)',
                'StdOut': r'StdOut=(\S+)',
                'StdErr': r'StdErr=(\S+)',
                'Command': r'Command=(.+?)(?=\n\s+\w+=|\Z)'
            }

            for key, pattern in patterns.items():
                match = re.search(pattern, output, re.MULTILINE | re.DOTALL)
                if match:
                    detail[key] = match.group(1).strip()

            detail["NodeList"] = self._normalize_null(detail.get("NodeList"))
            detail["QOS"] = self._normalize_null(detail.get("QOS"))
            return detail
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取作业详情失败: {e}")
            return None

    @staticmethod
    def _slurm_duration_seconds(value: str) -> float:
        """Convert a Slurm duration (``D-HH:MM:SS``) to seconds."""
        if not value or value in {"Unknown", "N/A"}:
            return 0.0
        try:
            day_parts = value.split("-", 1)
            days = int(day_parts[0]) if len(day_parts) == 2 else 0
            clock = day_parts[-1].split(":")
            if len(clock) == 3:
                hours, minutes, seconds = clock
            elif len(clock) == 2:
                hours, minutes, seconds = "0", clock[0], clock[1]
            else:
                return float(value)
            return days * 86400 + int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _slurm_size_bytes(value: str) -> int:
        """Convert sizes reported by Slurm (K/M/G/T/P, base 1024) to bytes."""
        if not value or value in {"Unknown", "N/A", "0"}:
            return 0
        match = re.fullmatch(
            r"\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?)(?:i?B)?\s*",
            value,
            re.IGNORECASE,
        )
        if not match:
            return 0
        number = float(match.group(1))
        unit = match.group(2).upper()
        power = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}[unit]
        return int(number * (1024 ** power))

    @staticmethod
    def _parse_tres(value: str) -> Dict[str, str]:
        tres = {}
        for item in (value or "").split(","):
            key, separator, item_value = item.partition("=")
            if separator and key:
                tres[key.strip()] = item_value.strip()
        return tres

    @classmethod
    def _tres_number(cls, tres: Dict[str, str], suffix: str) -> Optional[float]:
        values = []
        for key, value in tres.items():
            if key == suffix or key.endswith("/" + suffix) or key.endswith(suffix):
                try:
                    values.append(float(value))
                except (TypeError, ValueError):
                    continue
        return max(values) if values else None

    def get_job_resource_usage(
        self, job_id: str, *, job_detail: Optional[Dict] = None
    ) -> Optional[Dict]:
        """Return current resource usage for an active job using ``sstat``.

        GPU metrics are populated when the cluster exposes ``gres/gpuutil``
        and ``gres/gpumem`` through its job accounting configuration.
        """
        if not self.is_valid_job_id(job_id):
            return None

        detail = job_detail or self.get_job_detail(job_id)
        if not detail:
            return None

        allocation_tres = self._parse_tres(detail.get("AllocTRES", ""))
        requested_tres = self._parse_tres(detail.get("ReqTRES", ""))
        runtime_seconds = self._slurm_duration_seconds(detail.get("RunTime", ""))
        allocated_cpus = self._safe_int(detail.get("NumCPUs"))
        generic_gpu = allocation_tres.get("gres/gpu", "")
        if re.fullmatch(r"\d+(?:\.\d+)?", generic_gpu):
            allocated_gpus = int(float(generic_gpu))
        else:
            allocated_gpus = sum(
                int(float(value))
                for key, value in allocation_tres.items()
                if key.startswith("gres/gpu:")
                if re.fullmatch(r"\d+(?:\.\d+)?", value)
            )
        response = {
            "job_id": str(detail.get("JobId") or job_id),
            "state": detail.get("JobState", "UNKNOWN"),
            "collected_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "available": False,
            "message": "作业尚未产生可用的资源统计数据",
            "allocation": {
                "cpus": allocated_cpus,
                "nodes": self._safe_int(detail.get("NumNodes")),
                "memory_bytes": self._slurm_size_bytes(
                    allocation_tres.get("mem") or requested_tres.get("mem", "")
                ),
                "gpus": allocated_gpus,
            },
            "summary": {},
            "steps": [],
        }

        fields = (
            "JobID,NTasks,AveCPU,AveRSS,MaxRSS,AveDiskRead,AveDiskWrite,"
            "TRESUsageInAve,TRESUsageInMax,AllocTRES"
        )
        try:
            result = _run_slurm_command(
                [
                    "sstat", "--jobs", job_id, "--allsteps", "--noheader",
                    "--parsable2", f"--format={fields}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"查询作业 {job_id} 实时资源占用失败: {exc}")
            response["message"] = "暂时无法获取资源统计，请确认 Slurm 作业统计服务可用"
            return response

        steps = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("|")
            if len(parts) < 10:
                continue
            (step_id, tasks, ave_cpu, ave_rss, max_rss, disk_read,
             disk_write, tres_ave, tres_max, step_alloc_tres) = parts[:10]
            task_count = self._safe_int(tasks)
            average_cpu_seconds = self._slurm_duration_seconds(ave_cpu)
            total_cpu_seconds = average_cpu_seconds * task_count
            step_tres = self._parse_tres(step_alloc_tres)
            step_cpus = self._safe_int(step_tres.get("cpu"), allocated_cpus)
            denominator = runtime_seconds * step_cpus
            cpu_percent = (
                min(round(total_cpu_seconds / denominator * 100, 1), 100.0)
                if denominator else None
            )
            ave_tres = self._parse_tres(tres_ave)
            max_tres = self._parse_tres(tres_max)
            gpu_percent = self._tres_number(ave_tres, "gpuutil")
            gpu_memory_values = [
                self._slurm_size_bytes(value)
                for key, value in max_tres.items()
                if key == "gres/gpumem" or key.endswith("/gpumem")
            ]
            steps.append({
                "step_id": step_id,
                "allocated_cpus": step_cpus,
                "tasks": task_count,
                "average_cpu": ave_cpu,
                "total_cpu_seconds": total_cpu_seconds,
                "cpu_percent": cpu_percent,
                "average_rss_bytes": self._slurm_size_bytes(ave_rss),
                "peak_rss_bytes": self._slurm_size_bytes(max_rss),
                "disk_read_bytes": self._slurm_size_bytes(disk_read),
                "disk_write_bytes": self._slurm_size_bytes(disk_write),
                "gpu_percent": (
                    min(max(round(gpu_percent, 1), 0.0), 100.0)
                    if gpu_percent is not None else None
                ),
                "gpu_memory_bytes": max(gpu_memory_values, default=0),
            })

        if not steps:
            return response

        total_cpu_seconds = sum(step["total_cpu_seconds"] for step in steps)
        cpu_denominator = runtime_seconds * allocated_cpus
        gpu_values = [step["gpu_percent"] for step in steps if step["gpu_percent"] is not None]
        response.update({
            "available": True,
            "message": "",
            "summary": {
                "cpu_percent": (
                    min(
                        round(total_cpu_seconds / cpu_denominator * 100, 1),
                        100.0,
                    )
                    if cpu_denominator else None
                ),
                "memory_bytes": sum(
                    step["average_rss_bytes"] * max(step["tasks"], 1)
                    for step in steps
                ),
                "peak_rss_bytes": max(step["peak_rss_bytes"] for step in steps),
                "disk_read_bytes": sum(step["disk_read_bytes"] for step in steps),
                "disk_write_bytes": sum(step["disk_write_bytes"] for step in steps),
                "gpu_percent": round(max(gpu_values), 1) if gpu_values else None,
                "gpu_memory_bytes": max(step["gpu_memory_bytes"] for step in steps),
            },
            "steps": steps,
        })
        return response

    def update_job_priority(self, job_id: str, priority: int) -> bool:
        """Set a fixed job priority; zero holds the job in the queue."""
        if (
            not self.is_valid_job_id(job_id)
            or type(priority) is not int
            or not 0 <= priority <= 4294967294
        ):
            return False
        try:
            _run_slurm_command(
                ['scontrol', 'update', f'JobId={job_id}', f'Priority={priority}'],
                capture_output=True,
                text=True,
                check=True,
            )
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"调整作业优先级失败: {exc}")
            return False

    def cancel_job(self, job_id: str) -> bool:
        """取消作业

        Args:
            job_id: 作业ID
        """
        if not self.is_valid_job_id(job_id):
            return False
        try:
            result = _run_slurm_command(
                ['scancel', job_id],
                capture_output=True,
                text=True,
                check=True
            )
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"取消作业失败: {e}")
            return False

    def list_completed_jobs(self, limit: Optional[int] = 20) -> List[Dict]:
        """列出最近完成的作业

        Args:
            limit: 返回作业数量限制；传 None 表示不截断
        """
        try:
            # 使用 sacct 获取历史作业
            # -S: 开始时间 (今天)
            # -o: 输出格式
            # -X: 只显示作业记录,不显示作业步骤
            # -n: 不显示头部
            # --parsable2: 以制表符分隔的可解析格式输出
            # sacct 字段说明：
            # JobID | JobName | User | State | AllocCPUS | Elapsed | End | ExitCode
            cmd = """sacct -S today -o JobID,JobName,User,State,AllocCPUS,Elapsed,End,ExitCode -X -n --parsable2 | sort -t'|' -k7,7r"""
            result = _run_slurm_command(cmd, shell=True, capture_output=True, text=True, check=True)

            lines = result.stdout.strip().split('\n')
            jobs = []

            # 允许的状态前缀（必须用前缀匹配）
            valid_prefix = (
                'COMPLETED',
                'FAILED',
                'CANCELLED',
                'TIMEOUT',
                'OUT_OF_MEMORY',
                'PREEMPTED',   # 被抢占，很多系统视为“被取消”
                'NODE_FAIL'    # 节点故障导致结束
            )

            for line in lines:
                if not line.strip():
                    continue

                parts = line.split('|')
                if len(parts) < 8:
                    continue

                state = parts[3].strip()

                # 关键修复点：前缀匹配，而不是 state == "CANCELLED"
                if state.startswith(valid_prefix):
                    job = {
                        'job_id': parts[0],
                        'name': parts[1],
                        'user': parts[2],
                        'state': state,
                        'cpus': self._safe_int(parts[4]),
                        'alloc_cpus': self._safe_int(parts[4]),
                        'elapsed': parts[5],
                        'end_time': parts[6],
                        'exit_code': parts[7]
                    }
                    jobs.append(job)

                if limit is not None and limit > 0 and len(jobs) >= limit:
                    break

            return jobs

        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"查询历史作业失败: {e}")
            return []

    def get_job_stats(self) -> Dict:
        """获取作业统计信息"""
        try:
            all_jobs = self.list_jobs()
            completed_jobs = self.list_completed_jobs(limit=None)

            running_count = sum(1 for j in all_jobs if j['state'] == 'RUNNING')
            pending_count = sum(1 for j in all_jobs if j['state'] == 'PENDING')
            completed_count = sum(1 for j in completed_jobs if j['state'] == 'COMPLETED')
            failed_prefixes = ('FAILED', 'CANCELLED', 'TIMEOUT', 'OUT_OF_MEMORY')
            failed_count = sum(
                1 for j in completed_jobs if j['state'].startswith(failed_prefixes)
            )

            return {
                'running': running_count,
                'pending': pending_count,
                'completed': completed_count,
                'failed': failed_count
            }
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取作业统计失败: {e}")
            return {
                'running': 0,
                'pending': 0,
                'completed': 0,
                'failed': 0
            }

    def get_user_job_report(
        self,
        username: str,
        range_key: str = "day",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict:
        """获取用户历史作业与机时统计

        Args:
            username: 用户名
            range_key: day/week/month
        """
        start_date, end_date = self._resolve_report_period(
            range_key, start_date, end_date
        )
        jobs = []
        totals = {
            "total_jobs": 0,
            "completed_jobs": 0,
            "failed_jobs": 0,
            "cancelled_jobs": 0,
            "cpu_hours": 0.0,
            "gpu_hours": 0.0,
            "elapsed_hours": 0.0,
        }

        json_jobs = self._get_user_job_report_json(username, start_date, end_date)
        if json_jobs is None:
            return {
                "range": range_key,
                "start_date": start_date,
                "end_date": end_date,
                "jobs": jobs,
                "totals": totals,
            }

        jobs = json_jobs["jobs"]
        totals = json_jobs["totals"]

        tres_hours = self._get_user_tres_hours(username, start_date, end_date)
        if tres_hours is not None:
            totals.update(tres_hours)

        totals["cpu_hours"] = round(totals["cpu_hours"], 2)
        totals["gpu_hours"] = round(totals["gpu_hours"], 2)
        totals["elapsed_hours"] = round(totals["elapsed_hours"], 2)

        return {
            "range": range_key,
            "start_date": start_date,
            "end_date": end_date,
            "jobs": jobs[:50],
            "totals": totals,
        }

    @staticmethod
    def _resolve_report_period(
        range_key: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> tuple:
        """返回供 Slurm 查询使用的左闭右开时间区间。"""
        now = (now or datetime.now()).replace(microsecond=0)
        normalized_start = SlurmManager._normalize_date(start_date or "")
        normalized_end = SlurmManager._normalize_date(end_date or "")

        if normalized_start:
            start = datetime.strptime(normalized_start, "%Y-%m-%d")
        elif range_key == "month":
            start = now.replace(day=1, hour=0, minute=0, second=0)
        elif range_key == "week":
            start = (now - timedelta(days=now.weekday())).replace(
                hour=0, minute=0, second=0
            )
        else:
            start = now.replace(hour=0, minute=0, second=0)

        if normalized_end:
            end = datetime.strptime(normalized_end, "%Y-%m-%d") + timedelta(days=1)
        else:
            end = now

        return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")

    def _get_user_tres_hours(
        self, username: str, start_date: str, end_date: str
    ) -> Optional[Dict[str, float]]:
        """使用 sreport 的区间截断结果统计已分配核时和卡时。"""
        totals = {}
        for tres, field in (("cpu", "cpu_hours"), ("gres/gpu", "gpu_hours")):
            cmd = [
                "sreport",
                "-T",
                tres,
                "-t",
                "Seconds",
                "cluster",
                "UserUtilizationByAccount",
                f"Users={username}",
                f"Start={start_date}",
                f"End={end_date}",
                "-n",
                "-P",
                "format=Login,Used",
            ]
            try:
                result = _run_slurm_command(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except SlurmServiceUnavailable:
                raise
            except Exception as e:
                print(f"获取用户 {tres} 使用量失败: {e}")
                return None

            used_seconds = 0
            for line in result.stdout.splitlines():
                parts = line.strip().split("|")
                if len(parts) >= 2 and parts[0] == username:
                    used_seconds += self._safe_int(parts[1])
            totals[field] = round(used_seconds / 3600, 2)

        return totals

    def _get_user_job_report_json(
        self, username: str, start_date: str, end_date: Optional[str]
    ) -> Optional[Dict]:
        cmd = [
            "sacct",
            "-u",
            username,
            "-S",
            start_date,
            "-o",
            "JobID,JobName,State,ElapsedRaw,AllocCPUS,AllocTRES,Partition,Submit,Start,End",
            "-X",
            "-n",
            "--parsable2",
            "--json",
        ]
        if end_date:
            cmd[5:5] = ["-E", end_date]
        try:
            result = _run_slurm_command(
                cmd,
                capture_output=True,
                text=True,
                check=True,
            )
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取用户作业报表 JSON 失败: {e}")
            return None

        try:
            payload = json.loads(result.stdout)
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"解析 sacct JSON 失败: {e}")
            return None

        jobs = []
        totals = {
            "total_jobs": 0,
            "completed_jobs": 0,
            "failed_jobs": 0,
            "cancelled_jobs": 0,
            "cpu_hours": 0.0,
            "gpu_hours": 0.0,
            "elapsed_hours": 0.0,
        }

        for job in payload.get("jobs", []):
            job_id = job.get("job_id") or job.get("JobID")
            if not job_id:
                continue
            if isinstance(job_id, str) and "." in job_id:
                continue

            job_id_str = str(job_id)
            name = job.get("name") or job.get("JobName", "")

            state_value = ""
            state_obj = job.get("state") or {}
            if isinstance(state_obj, dict):
                current = state_obj.get("current") or []
                if isinstance(current, list) and current:
                    state_value = current[0]
                elif isinstance(current, str):
                    state_value = current
            if not state_value:
                state_value = job.get("State", "")

            time_obj = job.get("time") or {}
            elapsed_raw = self._safe_int(time_obj.get("elapsed", 0))
            elapsed_raw = self._clip_elapsed_to_period(
                elapsed_raw, time_obj, start_date, end_date
            )

            alloc_cpus = self._safe_int(
                (job.get("required") or {}).get("CPUs", 0)
            )
            if alloc_cpus == 0:
                tres = job.get("tres") or {}
                for source in ("allocated", "requested"):
                    for req in tres.get(source, []):
                        if req.get("type") == "cpu":
                            alloc_cpus = self._safe_int(req.get("count", 0))
                            break
                    if alloc_cpus:
                        break

            alloc_gpus = 0
            tres = job.get("tres") or {}
            for allocated in tres.get("allocated", []):
                if (
                    allocated.get("type") == "gres"
                    and allocated.get("name") == "gpu"
                ):
                    alloc_gpus = self._safe_int(allocated.get("count", 0))
                    break
            if alloc_gpus == 0:
                for requested in tres.get("requested", []):
                    if (
                        requested.get("type") == "gres"
                        and requested.get("name") == "gpu"
                    ):
                        alloc_gpus = self._safe_int(requested.get("count", 0))
                        break

            cpu_hours = (
                round((elapsed_raw * alloc_cpus) / 3600, 2)
                if elapsed_raw and alloc_cpus > 0
                else 0.0
            )
            gpu_hours = (
                round((elapsed_raw * alloc_gpus) / 3600, 2)
                if elapsed_raw and alloc_gpus > 0
                else 0.0
            )
            elapsed_hours = round(elapsed_raw / 3600, 2) if elapsed_raw else 0.0

            submit_time = self._format_epoch(time_obj.get("submission"))
            start_time = self._format_epoch(time_obj.get("start"))
            end_time = self._format_epoch(time_obj.get("end"))

            jobs.append(
                {
                    "job_id": job_id_str,
                    "name": name,
                    "state": state_value,
                    "elapsed_hours": elapsed_hours,
                    "cpu_hours": cpu_hours,
                    "gpu_hours": gpu_hours,
                    "alloc_cpus": alloc_cpus,
                    "alloc_gpus": alloc_gpus,
                    "partition": job.get("partition") or job.get("Partition", ""),
                    "submit_time": submit_time,
                    "start_time": start_time,
                    "end_time": end_time,
                }
            )

            totals["total_jobs"] += 1
            totals["cpu_hours"] += cpu_hours
            totals["gpu_hours"] += gpu_hours
            totals["elapsed_hours"] += elapsed_hours

            if state_value.startswith("COMPLETED"):
                totals["completed_jobs"] += 1
            elif state_value.startswith("CANCELLED"):
                totals["cancelled_jobs"] += 1
            elif state_value.startswith(
                ("FAILED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "PREEMPTED")
            ):
                totals["failed_jobs"] += 1

        totals["cpu_hours"] = round(totals["cpu_hours"], 2)
        totals["gpu_hours"] = round(totals["gpu_hours"], 2)
        totals["elapsed_hours"] = round(totals["elapsed_hours"], 2)

        return {"jobs": jobs, "totals": totals}

    @staticmethod
    def _clip_elapsed_to_period(
        elapsed_seconds: int,
        time_obj: Dict,
        start_date: str,
        end_date: Optional[str],
    ) -> int:
        """按作业与报表区间的重叠比例截断 Slurm ElapsedRaw。"""
        if elapsed_seconds <= 0 or not end_date:
            return elapsed_seconds

        try:
            period_start = datetime.fromisoformat(start_date).timestamp()
            period_end = datetime.fromisoformat(end_date).timestamp()
            job_start = int(time_obj.get("start", 0))
            job_end = int(time_obj.get("end", 0))
            if job_start <= 0:
                return elapsed_seconds
            if job_end <= job_start or job_end >= 4294967294:
                job_end = job_start + elapsed_seconds

            wall_seconds = job_end - job_start
            overlap_seconds = max(
                0,
                min(job_end, period_end) - max(job_start, period_start),
            )
            if overlap_seconds >= wall_seconds:
                return elapsed_seconds
            return int(round(elapsed_seconds * overlap_seconds / wall_seconds))
        except (TypeError, ValueError, OverflowError):
            return elapsed_seconds

    @staticmethod
    def _format_epoch(value: Optional[int]) -> str:
        try:
            if value is None:
                return "Unknown"
            if isinstance(value, dict):
                value = value.get("number")
            value = int(value)
            if value <= 0 or value >= 4294967294:
                return "Unknown"
            return datetime.fromtimestamp(value).isoformat(timespec="seconds")
        except SlurmServiceUnavailable:
            raise
        except Exception:
            return "Unknown"

    @staticmethod
    def _safe_int(value: str, default: int = 0) -> int:
        try:
            return int(value)
        except SlurmServiceUnavailable:
            raise
        except Exception:
            return default

    @staticmethod
    def _normalize_null(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        if stripped in {"(null)", "null", "NULL", "N/A", "None"}:
            return None
        return stripped

    @staticmethod
    def _normalize_date(value: str) -> Optional[str]:
        try:
            value = value.strip()
            if not value:
                return None
            datetime.strptime(value, "%Y-%m-%d")
            return value
        except SlurmServiceUnavailable:
            raise
        except Exception:
            return None

    def list_accounts(self) -> List[Dict]:
        """列出配置集群中存在 Association 的 Slurm 账户。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None:
            return []
        try:
            association_result = _run_slurm_command(
                [
                    "sacctmgr",
                    "show",
                    "assoc",
                    "where",
                    f"cluster={cluster_name}",
                    "format=Account",
                    "-n",
                    "-P",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            local_accounts = set()
            for line in association_result.stdout.splitlines():
                account_name = line.split("|", 1)[0].strip()
                if account_name:
                    local_accounts.add(account_name)
            if not local_accounts:
                return []

            result = _run_slurm_command(
                ["sacctmgr", "show", "account", "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(result.stdout or "{}")
            accounts = data.get("accounts", []) or []
            items: List[Dict] = []
            for account in accounts:
                name = account.get("name") or ""
                if name not in local_accounts:
                    continue
                items.append(
                    {
                        "name": name,
                        "description": account.get("description") or "",
                        "organization": account.get("organization") or "",
                        "coordinators": account.get("coordinators") or [],
                        "flags": account.get("flags") or [],
                    }
                )
            return sorted(items, key=lambda x: x.get("name", ""))
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取 Slurm 账户失败: {e}")
            return []

    def get_account_tres_minutes(
        self, account: str
    ) -> Optional[Dict[str, Optional[int]]]:
        """读取账户级 GrpTRESMins 上限（不包含用户关联）。"""
        cluster_name = self._configured_cluster_name()
        if not self._is_valid_slurm_name(account) or cluster_name is None:
            return None
        try:
            # GrpTRESMins is stored on the account association, not on the
            # account metadata row returned by `show account`.
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "show",
                    "assoc",
                    "where",
                    f"cluster={cluster_name}",
                    f"account={account}",
                    "user=",
                    self._partition_selector(None),
                    "format=Account,Partition,GrpTRESMins",
                    "-n",
                    "-P",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            for line in result.stdout.splitlines():
                parts = line.strip().split("|", 2)
                if (
                    len(parts) == 3
                    and parts[0].strip() == account
                    and not parts[1].strip()
                ):
                    return self._parse_tres_minutes(parts[2].strip())
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取账户 TRES 限额失败: {e}")
        return None

    def set_account_tres_minutes(
        self,
        account: str,
        cpu_minutes: Optional[int] = None,
        gpu_minutes: Optional[int] = None,
        comment: Optional[str] = None,
    ) -> bool:
        """设置账户级 GrpTRESMins。"""
        cluster_name = self._configured_cluster_name()
        if not self._is_valid_slurm_name(account) or cluster_name is None:
            return False
        parts = []
        if cpu_minutes is not None:
            parts.append(f"cpu={int(cpu_minutes)}")
        if gpu_minutes is not None:
            parts.append(f"gres/gpu={int(gpu_minutes)}")
        if not parts or (
            comment is not None and ("\n" in comment or "\r" in comment)
        ):
            return False
        try:
            args = [
                "sacctmgr",
                "-i",
                "modify",
                "account",
                f"name={account}",
                f"cluster={cluster_name}",
                self._partition_selector(None),
                "set",
                f"GrpTRESMins={','.join(parts)}",
            ]
            if comment is not None:
                args.append(f"Comment={comment}")
            _run_slurm_command(args, capture_output=True, text=True, check=True)
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"设置账户 TRES 限额失败: {e}")
            return False

    def create_account(
        self,
        name: str,
        description: Optional[str] = None,
        organization: Optional[str] = None,
    ) -> bool:
        """创建 Slurm 账户。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None or not self._is_valid_slurm_name(name):
            return False
        try:
            args = [
                "sacctmgr",
                "-i",
                "add",
                "account",
                f"name={name}",
                f"cluster={cluster_name}",
            ]
            if description:
                args.append(f"Description={description}")
            if organization:
                args.append(f"Organization={organization}")

            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(f"Slurm 创建账户 {name} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 创建账户失败: {e}")
            return False

    def update_account(
        self,
        name: str,
        description: Optional[str] = None,
        organization: Optional[str] = None,
    ) -> bool:
        """更新 Slurm 账户。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None or not self._is_valid_slurm_name(name):
            return False
        try:
            changes = []
            if description is not None:
                changes.append(f"Description={description}")
            if organization is not None:
                changes.append(f"Organization={organization}")

            if not changes:
                return True

            args = [
                "sacctmgr",
                "-i",
                "modify",
                "account",
                f"name={name}",
                f"cluster={cluster_name}",
                "set",
            ]
            args.extend(changes)
            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(f"Slurm 更新账户 {name} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 更新账户失败: {e}")
            return False

    def delete_account(self, name: str) -> bool:
        """删除 Slurm 账户。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None or not self._is_valid_slurm_name(name):
            return False
        try:
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "-i",
                    "delete",
                    "account",
                    f"name={name}",
                    f"cluster={cluster_name}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            print(f"Slurm 删除账户 {name} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 删除账户失败: {e}")
            return False

    def list_qos(self) -> List[Dict]:
        """列出 Slurm QoS 配置。"""
        try:
            result = _run_slurm_command(["sacctmgr", "show", "qos", "--json"], capture_output=True, text=True, check=True)
            records = json.loads(result.stdout or "{}").get("qos", []) or []
            return sorted([{
                "name": q.get("name") or "",
                "description": q.get("description") or "",
                "priority": self._qos_number(q.get("priority")),
                "flags": q.get("flags") or [],
                "max_wall": self._qos_limit(q, "wall_clock", "per", "qos"),
                "max_jobs_pu": self._qos_limit(q, "jobs", "active_jobs", "per", "user"),
                "max_submit_jobs_pu": self._qos_limit(q, "jobs", "per", "user"),
                "max_tres_pu": self._qos_tres(q),
                "max_jobs_pa": self._qos_limit(q, "jobs", "active_jobs", "per", "account"),
                "max_submit_jobs_pa": self._qos_limit(q, "jobs", "per", "account"),
                "max_tres_pa": self._qos_tres(q, "account"),
                "usage_factor": self._qos_number(q.get("usage_factor")),
            } for q in records], key=lambda item: item["name"])
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"获取 Slurm QoS 失败: {exc}")
            return []

    @staticmethod
    def _qos_number(value):
        """从 Slurm JSON 的 {number, infinite, set} 包装值取数字。"""
        if isinstance(value, dict):
            if value.get("infinite") or value.get("set") is False:
                return None
            return value.get("number")
        return value

    @classmethod
    def _qos_limit(cls, qos: Dict, *path):
        value = qos.get("limits", {}).get("max", {})
        for key in path:
            value = value.get(key, {}) if isinstance(value, dict) else {}
        if isinstance(value, dict) and {"number", "infinite", "set"}.intersection(value):
            return cls._qos_number(value)
        return None if value in (None, "", {}) else value

    @classmethod
    def _qos_tres(cls, qos: Dict, scope: str = "user"):
        values = qos.get("limits", {}).get("max", {}).get("tres", {}).get("per", {}).get(scope, [])
        if not isinstance(values, list):
            return values or ""
        rendered = []
        for item in values:
            if isinstance(item, dict):
                name = item.get("type") or item.get("name") or item.get("tres")
                if item.get("type") and item.get("name"):
                    name = f"{item['type']}/{item['name']}"
                number = cls._qos_number(item.get("count", item.get("value")))
                if name and number is not None:
                    rendered.append(f"{name}={number}")
            elif item:
                rendered.append(str(item))
        return ",".join(rendered)

    @staticmethod
    def _qos_changes(description=None, priority=None, max_wall=None,
                     max_jobs_pu=None, max_submit_jobs_pu=None, max_tres_pu=None,
                     max_jobs_pa=None, max_submit_jobs_pa=None, max_tres_pa=None):
        changes = []
        if description is not None: changes.append(f"Description={description}")
        if priority is not None: changes.append(f"Priority={priority}")
        if max_wall is not None: changes.append(f"MaxWall={max_wall or '-1'}")
        if max_jobs_pu is not None: changes.append(f"MaxJobsPU={max_jobs_pu or '0'}")
        if max_submit_jobs_pu is not None: changes.append(f"MaxSubmitJobsPU={max_submit_jobs_pu or '0'}")
        if max_tres_pu is not None: changes.append(f"MaxTRESPU={max_tres_pu or 'NONE'}")
        if max_jobs_pa is not None: changes.append(f"MaxJobsPA={max_jobs_pa or '0'}")
        if max_submit_jobs_pa is not None: changes.append(f"MaxSubmitJobsPA={max_submit_jobs_pa or '0'}")
        if max_tres_pa is not None: changes.append(f"MaxTRESPA={max_tres_pa or 'NONE'}")
        return changes

    def create_qos(self, name: str, **kwargs) -> bool:
        try:
            args = ["sacctmgr", "-i", "add", "qos", f"name={name}"]
            args.extend(self._qos_changes(**kwargs))
            _run_slurm_command(args, capture_output=True, text=True, check=True)
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"创建 Slurm QoS 失败: {exc}")
            return False

    def update_qos(self, name: str, **kwargs) -> bool:
        try:
            # Omitted fields stay unchanged; explicit null removes a limit.
            for field in ("max_wall", "max_jobs_pu", "max_submit_jobs_pu",
                          "max_jobs_pa", "max_submit_jobs_pa"):
                if field in kwargs and kwargs[field] in (None, ""):
                    kwargs[field] = -1
            clear_tres = [
                field for field in ("max_tres_pu", "max_tres_pa")
                if field in kwargs and not (kwargs[field] or "").strip()
            ]
            if clear_tres:
                current = next((q for q in self.list_qos() if q["name"] == name), None)
                if current is None:
                    return False
                for field in clear_tres:
                    # Slurm requires an explicit -1 for each configured resource.
                    resources = self._parse_tres(current.get(field) or "")
                    kwargs[field] = ",".join(f"{resource}=-1" for resource in resources) or None
            changes = self._qos_changes(**kwargs)
            if not changes:
                return True
            args = ["sacctmgr", "-i", "modify", "qos", f"name={name}", "set"]
            args.extend(changes)
            _run_slurm_command(args, capture_output=True, text=True, check=True)
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"更新 Slurm QoS 失败: {exc}")
            return False

    def delete_qos(self, name: str) -> bool:
        try:
            _run_slurm_command(["sacctmgr", "-i", "delete", "qos", f"name={name}"], capture_output=True, text=True, check=True)
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as exc:
            print(f"删除 Slurm QoS 失败: {exc}")
            return False

    def list_associations(self, account: Optional[str] = None) -> List[Dict]:
        """列出 Slurm 账户关联（association）。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None:
            return []
        try:
            if not account:
                account = os.getenv("SLURM_DEFAULT_ACCOUNT", "acdiost")
            if not self._is_valid_slurm_name(account):
                return []
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "show",
                    "assoc",
                    f"cluster={cluster_name}",
                    f"account={account}",
                    "format=Cluster,Account,User%20,Partition,Qos,Comment",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(result.stdout or "{}")
            assocs = data.get("associations", []) or []
            items: List[Dict] = []
            for assoc in assocs:
                default_qos = ""
                default_info = assoc.get("default") or {}
                if isinstance(default_info, dict):
                    default_qos = default_info.get("qos") or ""
                grp_tres_mins = {}
                max_info = assoc.get("max") or {}
                tres_info = max_info.get("tres") if isinstance(max_info, dict) else {}
                group_info = tres_info.get("group") if isinstance(tres_info, dict) else {}
                minutes = group_info.get("minutes") if isinstance(group_info, dict) else []
                if isinstance(minutes, list):
                    for item in minutes:
                        if not isinstance(item, dict):
                            continue
                        t_type = item.get("type") or ""
                        t_name = item.get("name") or ""
                        count = item.get("count")
                        if not t_type:
                            continue
                        key = f"{t_type}/{t_name}" if t_name else t_type
                        try:
                            grp_tres_mins[key] = int(count)
                        except SlurmServiceUnavailable:
                            raise
                        except Exception:
                            continue
                items.append(
                    {
                        "id": assoc.get("id"),
                        "cluster": assoc.get("cluster") or "",
                        "account": assoc.get("account") or "",
                        "user": assoc.get("user") or "",
                        "partition": assoc.get("partition") or "",
                        "qos": assoc.get("qos") or [],
                        "default_qos": default_qos,
                        "comment": assoc.get("comment") or assoc.get("Comment") or "",
                        "is_default": assoc.get("is_default"),
                        "shares_raw": assoc.get("shares_raw"),
                        "parent_account": assoc.get("parent_account") or "",
                        "grp_tres_mins": grp_tres_mins,
                        "cpu_minutes": grp_tres_mins.get("cpu"),
                        "gpu_minutes": grp_tres_mins.get("gres/gpu"),
                    }
                )
            global_associations = {
                (item["cluster"], item["account"], item["user"])
                for item in items
                if item["user"] and not item["partition"]
            }
            for item in items:
                identity = (item["cluster"], item["account"], item["user"])
                if not item["user"]:
                    item["partition_access_status"] = "account_level"
                elif not item["partition"]:
                    item["partition_access_status"] = "global"
                elif identity in global_associations:
                    item["partition_access_status"] = "overridden_by_global"
                else:
                    item["partition_access_status"] = "restricted"
            return items
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取 Slurm 关联失败: {e}")
            return []

    def get_users_tres_limits(self) -> Dict[str, Dict[str, Optional[int]]]:
        """批量读取用户 TRES 限额、有效用量和剩余量，优先使用全局关联。"""
        try:
            result = _run_slurm_command(
                ["scontrol", "show", "assoc_mgr", "flags=assoc"],
                capture_output=True,
                text=True,
                check=True,
            )
            candidates: Dict[str, List[Dict]] = {}
            for record in self._parse_assoc_mgr_tres_records(result.stdout):
                if not record["username"]:
                    continue
                candidates.setdefault(record["username"], []).append(record)

            values_by_user: Dict[str, Dict[str, Optional[int]]] = {}
            for username, records in candidates.items():
                selected = next(
                    (record for record in records if not record["partition"]),
                    records[0],
                )
                cpu_limit = selected["cpu_minutes"]
                gpu_limit = selected["gpu_minutes"]
                cpu_used = selected["cpu_used_minutes"]
                gpu_used = selected["gpu_used_minutes"]
                values_by_user[username] = {
                    "cpu_minutes": cpu_limit,
                    "gpu_minutes": gpu_limit,
                    "cpu_used_minutes": cpu_used,
                    "gpu_used_minutes": gpu_used,
                    "cpu_remaining_minutes": (
                        None if cpu_limit is None else max(cpu_limit - cpu_used, 0)
                    ),
                    "gpu_remaining_minutes": (
                        None if gpu_limit is None else max(gpu_limit - gpu_used, 0)
                    ),
                }
            return values_by_user
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取用户核时/卡时限额和用量失败: {e}")
            return {}

    def get_accounts_tres_usage_minutes(self) -> Dict[str, Dict[str, int]]:
        """批量读取账户 Association 的累计 TRES 用量，优先使用全局关联。"""
        try:
            result = _run_slurm_command(
                ["scontrol", "show", "assoc_mgr", "flags=assoc"],
                capture_output=True,
                text=True,
                check=True,
            )
            candidates: Dict[str, List[Dict]] = {}
            for record in self._parse_assoc_mgr_tres_records(result.stdout):
                if record["username"]:
                    continue
                candidates.setdefault(record["account"], []).append(record)

            values_by_account: Dict[str, Dict[str, int]] = {}
            for account, records in candidates.items():
                selected = next(
                    (record for record in records if not record["partition"]),
                    records[0],
                )
                values_by_account[account] = {
                    "cpu_used_minutes": selected["cpu_used_minutes"],
                    "gpu_used_minutes": selected["gpu_used_minutes"],
                }
            return values_by_account
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取账户核时/卡时用量失败: {e}")
            return {}

    @classmethod
    def _parse_assoc_mgr_tres_records(cls, output: str) -> List[Dict]:
        records: List[Dict] = []
        blocks = re.split(r"(?=^ClusterName=)", output, flags=re.MULTILINE)
        header_pattern = re.compile(
            r"^ClusterName=(\S+)\s+Account=(\S*)\s+"
            r"UserName=([^\s(]*)(?:\([^)]*\))?\s+Partition=(\S*)\s+"
        )
        for block in blocks:
            header = header_pattern.search(block)
            if not header:
                continue
            cluster, account, username, partition = header.groups()
            if (
                not cls._is_valid_slurm_name(cluster)
                or not cls._is_valid_slurm_name(account)
                or (username and not cls._is_valid_slurm_name(username))
            ):
                continue
            tres_line = re.search(
                r"^\s*GrpTRESMins=(.+)$", block, flags=re.MULTILINE
            )
            if not tres_line:
                continue

            record = {
                "cluster": cluster,
                "account": account,
                "username": username,
                "partition": partition,
            }
            for tres, prefix in (("cpu", "cpu"), ("gres/gpu", "gpu")):
                match = re.search(
                    rf"(?:^|,){re.escape(tres)}=([^,(]+)\((\d+)\)",
                    tres_line.group(1),
                )
                raw_limit, raw_used = match.groups() if match else ("N", "0")
                record[f"{prefix}_minutes"] = (
                    None if raw_limit == "N" else int(raw_limit)
                )
                record[f"{prefix}_used_minutes"] = int(raw_used)
            records.append(record)
        return records

    def create_association(
        self,
        username: str,
        account: str,
        partition: Optional[str] = None,
        qos: Optional[str] = None,
        default_qos: Optional[str] = None,
    ) -> bool:
        """创建 Slurm 用户关联。"""
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition is not None and not self._is_valid_slurm_name(partition))
        ):
            return False
        try:
            args = [
                "sacctmgr",
                "-i",
                "add",
                "user",
                f"name={username}",
                f"cluster={cluster_name}",
                f"account={account}",
            ]
            if partition:
                args.append(f"partition={partition}")
            if qos:
                args.append(f"qos={qos}")
            if default_qos:
                args.append(f"defaultqos={default_qos}")
            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(f"Slurm 创建关联 {username}/{account} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 创建关联失败: {e}")
            return False

    def update_association(
        self,
        username: str,
        account: str,
        partition: Optional[str] = None,
        qos: Optional[str] = None,
        default_qos: Optional[str] = None,
    ) -> bool:
        """更新 Slurm 用户关联的 QoS 属性；partition 仅用于定位关联。"""
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition and not self._is_valid_slurm_name(partition))
        ):
            return False
        try:
            changes = []
            if qos is not None:
                changes.append(f"Qos={qos}" if qos else "Qos=''")
            if default_qos is not None:
                changes.append(
                    f"DefaultQOS={default_qos}" if default_qos else "DefaultQOS=-1"
                )
            if not changes:
                return True

            args = [
                "sacctmgr",
                "-i",
                "modify",
                "user",
                f"name={username}",
                f"cluster={cluster_name}",
                f"account={account}",
                self._partition_selector(partition),
            ]
            args.append("set")
            args.extend(changes)
            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(f"Slurm 更新关联 {username}/{account} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 更新关联失败: {e}")
            return False

    def delete_association(
        self, username: str, account: str, partition: Optional[str] = None
    ) -> bool:
        """删除 Slurm 用户关联。"""
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition and not self._is_valid_slurm_name(partition))
        ):
            return False
        try:
            args = [
                "sacctmgr",
                "-i",
                "delete",
                "user",
                f"name={username}",
                f"cluster={cluster_name}",
                f"account={account}",
                self._partition_selector(partition),
            ]
            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(f"Slurm 删除关联 {username}/{account} 成功: {result.stdout}")
            return True
        except subprocess.CalledProcessError as exc:
            output = "\n".join(
                text.strip() for text in (exc.stderr, exc.stdout)
                if isinstance(text, str) and text.strip()
            )
            print(f"Slurm 删除关联失败: {exc}; Slurm 输出: {output}")
            if "default account" in output.lower():
                raise SlurmAssociationDeleteError(
                    "Slurm 拒绝删除默认账户关联。请先到“Slurm 用户管理”将默认账户"
                    "改为另一个已关联账户，再删除此关联；若要移除用户在当前集群"
                    "的全部关联，请使用该页面的“删除”操作。",
                    status_code=409,
                ) from exc
            if "nothing deleted" in output.lower():
                raise SlurmAssociationDeleteError(
                    "未找到可删除的关联，请刷新列表后重试。", status_code=404
                ) from exc
            raise SlurmAssociationDeleteError(
                f"Slurm 删除关联失败：{output[:2000] or '命令未返回错误详情'}"
            ) from exc
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 删除关联失败: {e}")
            return False

    def set_association_tres_minutes(
        self,
        username: str,
        account: str,
        cpu_minutes: Optional[int] = None,
        gpu_minutes: Optional[int] = None,
        partition: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> bool:
        """设置关联的 GrpTRESMins（核时/卡时）。"""
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition is not None and not self._is_valid_slurm_name(partition))
        ):
            return False
        try:
            parts = []
            if cpu_minutes is not None:
                parts.append(f"cpu={int(cpu_minutes)}")
            if gpu_minutes is not None:
                parts.append(f"gres/gpu={int(gpu_minutes)}")
            if not parts:
                return True

            value = ",".join(parts)
            args = [
                "sacctmgr",
                "-i",
                "modify",
                "user",
                f"name={username}",
                "where",
                f"cluster={cluster_name}",
                f"account={account}",
                self._partition_selector(partition),
            ]
            set_values = [f"GrpTRESMins={value}"]
            if comment is not None:
                if "\n" in comment or "\r" in comment:
                    return False
                set_values.append(f"Comment={comment}")
            args.extend(["set", *set_values])
            result = _run_slurm_command(args, capture_output=True, text=True, check=True)
            print(
                f"Slurm 设置 GrpTRESMins {username}/{account} 成功"
                f" comment={comment!r}: {result.stdout}"
            )
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 设置 GrpTRESMins 失败: {e}")
            return False

    @classmethod
    def _is_valid_slurm_name(cls, value: Optional[str]) -> bool:
        return bool(value and cls._slurm_name_pattern.fullmatch(value))

    @staticmethod
    def _parse_tres_minutes(value: str) -> Dict[str, Optional[int]]:
        limits: Dict[str, Optional[int]] = {"cpu": None, "gres/gpu": None}
        for item in (value or "").split(","):
            if "=" not in item:
                continue
            name, raw_count = item.split("=", 1)
            name = name.strip()
            if name not in limits:
                continue
            try:
                limits[name] = int(raw_count)
            except (TypeError, ValueError):
                continue
        return limits

    def get_user_default_account(self, username: str) -> Optional[str]:
        if not self._is_valid_slurm_name(username):
            return None
        try:
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "show",
                    "user",
                    f"name={username}",
                    "format=User,DefaultAccount",
                    "-n",
                    "-P",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            for line in result.stdout.splitlines():
                parts = line.strip().split("|")
                if len(parts) >= 2 and parts[0] == username:
                    account = parts[1].strip()
                    return account if self._is_valid_slurm_name(account) else None
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取 Slurm 用户默认账户失败: {e}")
        return None

    def get_association_tres_minutes(
        self, username: str, account: str, partition: Optional[str] = None
    ) -> Optional[Dict[str, Optional[int]]]:
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition is not None and not self._is_valid_slurm_name(partition))
        ):
            return None
        try:
            args = [
                "sacctmgr",
                "show",
                "assoc",
                "where",
                f"cluster={cluster_name}",
                f"user={username}",
                f"account={account}",
                self._partition_selector(partition),
            ]
            args.extend(
                ["format=User,Account,Partition,GrpTRESMins", "-n", "-P"]
            )
            result = _run_slurm_command(
                args,
                capture_output=True,
                text=True,
                check=True,
            )
            for line in result.stdout.splitlines():
                parts = line.strip().split("|")
                if len(parts) < 4 or parts[0] != username or parts[1] != account:
                    continue
                association_partition = parts[2].strip()
                expected_partition = partition or ""
                if association_partition == expected_partition:
                    return self._parse_tres_minutes(parts[3])
            return None
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取 Slurm 关联 TRES 限额失败: {e}")
            return None

    def get_user_tres_usage_minutes(
        self,
        username: str,
        account: str,
        partition: Optional[str] = None,
    ) -> Optional[Dict[str, int]]:
        cluster_name = self._configured_cluster_name()
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
            or (partition is not None and not self._is_valid_slurm_name(partition))
        ):
            return None
        try:
            result = _run_slurm_command(
                [
                    "scontrol",
                    "show",
                    "assoc_mgr",
                    "flags=assoc",
                    f"users={username}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取用户 TRES 有效用量失败: {e}")
            return None

        expected_partition = partition or ""
        for record in self._parse_assoc_mgr_tres_records(result.stdout):
            if (
                record["cluster"] != cluster_name
                or record["account"] != account
                or record["username"] != username
                or record["partition"] != expected_partition
            ):
                continue
            return {
                "cpu": record["cpu_used_minutes"],
                "gres/gpu": record["gpu_used_minutes"],
            }
        return None

    @staticmethod
    def _hours_to_minutes(hours: Optional[float]) -> int:
        if hours is None:
            return 0
        try:
            value = Decimal(str(hours))
            if not value.is_finite() or value == 0:
                return 0
            return int((value * 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except (InvalidOperation, TypeError, ValueError):
            return 0

    def grant_user_tres_hours(
        self,
        username: str,
        cpu_hours: Optional[float] = None,
        gpu_hours: Optional[float] = None,
        account: Optional[str] = None,
        partition: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> Optional[Dict]:
        """增加或扣除用户核时/卡时，并回读验证关联的 GrpTRESMins。"""
        if not self._is_valid_slurm_name(username):
            return None
        if account is not None and not self._is_valid_slurm_name(account):
            return None
        if partition is not None and not self._is_valid_slurm_name(partition):
            return None

        cpu_grant = self._hours_to_minutes(cpu_hours)
        gpu_grant = self._hours_to_minutes(gpu_hours)
        if cpu_grant == 0 and gpu_grant == 0:
            return None

        with self._tres_grant_lock:
            resolved_account = account or self.get_user_default_account(username)
            if not self._is_valid_slurm_name(resolved_account):
                return None

            association_kwargs = {}
            if partition is not None:
                association_kwargs["partition"] = partition
            limits = self.get_association_tres_minutes(
                username, resolved_account, **association_kwargs
            )
            usage = self.get_user_tres_usage_minutes(
                username, resolved_account, **association_kwargs
            )
            if limits is None or usage is None:
                return None

            cpu_limit = limits.get("cpu")
            gpu_limit = limits.get("gres/gpu")
            new_cpu_limit = cpu_limit
            new_gpu_limit = gpu_limit
            if cpu_grant > 0:
                new_cpu_limit = max(cpu_limit or 0, usage["cpu"]) + cpu_grant
            elif cpu_grant < 0:
                if cpu_limit is None:
                    return None
                new_cpu_limit = max(usage["cpu"], cpu_limit + cpu_grant)
            if gpu_grant > 0:
                new_gpu_limit = max(gpu_limit or 0, usage["gres/gpu"]) + gpu_grant
            elif gpu_grant < 0:
                if gpu_limit is None:
                    return None
                new_gpu_limit = max(usage["gres/gpu"], gpu_limit + gpu_grant)

            write_kwargs = {
                "username": username,
                "account": resolved_account,
                "cpu_minutes": new_cpu_limit,
                "gpu_minutes": new_gpu_limit,
                **association_kwargs,
            }
            if comment is not None:
                write_kwargs["comment"] = comment
            if not self.set_association_tres_minutes(**write_kwargs):
                return None

            verified = self.get_association_tres_minutes(
                username, resolved_account, **association_kwargs
            )
            if verified is None:
                return None
            if new_cpu_limit is not None and verified.get("cpu") != new_cpu_limit:
                return None
            if new_gpu_limit is not None and verified.get("gres/gpu") != new_gpu_limit:
                return None

            return {
                "account": resolved_account,
                "partition": partition,
                "cpu_granted_minutes": cpu_grant,
                "gpu_granted_minutes": gpu_grant,
                "cpu_used_minutes": usage["cpu"],
                "gpu_used_minutes": usage["gres/gpu"],
                "cpu_limit_minutes": verified.get("cpu"),
                "gpu_limit_minutes": verified.get("gres/gpu"),
                "comment": comment,
                "remaining_cpu_minutes": self._remaining_tres_minutes(
                    verified.get("cpu"), usage["cpu"]
                ),
                "remaining_gpu_minutes": self._remaining_tres_minutes(
                    verified.get("gres/gpu"), usage["gres/gpu"]
                ),
            }

    def _user_command(self, arguments: List[str]) -> str:
        """Run a user command without hiding an unavailable accounting service."""
        try:
            result = _run_slurm_command(
                ["sacctmgr", *arguments], capture_output=True, text=True,
                check=True, timeout=30,
            )
            return result.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Slurm 用户操作失败，请检查 slurmdbd 状态和命令权限") from exc

    def _user_cluster(self) -> str:
        cluster = self._configured_cluster_name()
        if cluster is None:
            raise RuntimeError("SLURM_CLUSTER_NAME 未配置或格式无效")
        return cluster

    def list_slurm_users(self) -> List[Dict]:
        """Return one row per user across all accounts in this cluster."""
        cluster = self._user_cluster()
        output = self._user_command([
            "show", "user", "WithAssoc", f"cluster={cluster}",
            "format=User,DefaultAccount,AdminLevel,Cluster,Account,Partition",
            "-n", "-P",
        ])
        users: Dict[str, Dict] = {}
        for line in output.splitlines():
            if not line.strip():
                continue
            fields = [field.strip() for field in line.split("|")]
            if len(fields) < 6:
                raise RuntimeError("Slurm 用户列表返回格式无效")
            username, default_account, admin_level, row_cluster, account, partition = fields[:6]
            if not username or row_cluster != cluster:
                continue
            item = users.setdefault(username, {
                "username": username, "default_account": default_account,
                "admin_level": admin_level, "cluster": cluster,
                "accounts": [], "associations": [],
            })
            if account and account not in item["accounts"]:
                item["accounts"].append(account)
            association = {"account": account, "partition": partition}
            if account and association not in item["associations"]:
                item["associations"].append(association)
        for item in users.values():
            item["accounts"].sort()
        return sorted(users.values(), key=lambda item: item["username"])

    def create_slurm_user(self, username: str, account: str) -> None:
        cluster = self._user_cluster()
        if not all(self._is_valid_slurm_name(value) for value in (username, account)):
            raise ValueError("用户名或账户名格式无效")
        if any(item["username"] == username for item in self.list_slurm_users()):
            raise FileExistsError("用户已在当前集群中存在，请使用关联管理添加账户")
        self._user_command([
            "-i", "add", "user", f"name={username}", f"cluster={cluster}",
            f"account={account}", f"defaultaccount={account}",
        ])

    def update_slurm_user(self, username: str, default_account: str) -> None:
        cluster = self._user_cluster()
        if not all(self._is_valid_slurm_name(value) for value in (username, default_account)):
            raise ValueError("用户名或账户名格式无效")
        target = next((item for item in self.list_slurm_users()
                       if item["username"] == username), None)
        if target is None:
            raise LookupError("当前集群中不存在此 Slurm 用户")
        if default_account not in target["accounts"]:
            raise ValueError("默认账户必须是用户在当前集群中已关联的账户")
        self._user_command([
            "-i", "modify", "user", "where", f"name={username}",
            f"cluster={cluster}", "set", f"defaultaccount={default_account}",
        ])

    def delete_slurm_user(self, username: str) -> None:
        cluster = self._user_cluster()
        if not self._is_valid_slurm_name(username):
            raise ValueError("用户名格式无效")
        if not any(item["username"] == username for item in self.list_slurm_users()):
            raise LookupError("当前集群中不存在此 Slurm 用户")
        self._user_command([
            "-i", "delete", "user", "where", f"name={username}",
            f"cluster={cluster}",
        ])

    def add_user_account(self, username: str, account: Optional[str] = None) -> bool:
        """添加用户到 Slurm 账户系统

        Args:
            username: 用户名
            account: Slurm 账户名,默认从环境变量 SLURM_DEFAULT_ACCOUNT 读取,或使用 "dawn"
        """
        cluster_name = self._configured_cluster_name()
        if not account:
            account = os.getenv('SLURM_DEFAULT_ACCOUNT', 'dawn')
        if (
            cluster_name is None
            or not self._is_valid_slurm_name(username)
            or not self._is_valid_slurm_name(account)
        ):
            return False

        try:
            # 使用 sacctmgr 添加用户账户
            # -i: 立即执行,不需要确认
            # account=账户名: 指定用户所属账户
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "-i",
                    "add",
                    "user",
                    f"name={username}",
                    f"cluster={cluster_name}",
                    f"account={account}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            print(f"Slurm 添加用户 {username} 到账户 {account} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 添加用户失败: {e}")
            return False

    def snapshot_user_associations(self, username: str) -> Optional[Dict]:
        """捕获用户在当前集群中的完整 Slurm 关联状态，供删除失败时精确回滚。"""
        cluster_name = self._configured_cluster_name()
        if cluster_name is None or not self._is_valid_slurm_name(username):
            return None

        try:
            assoc_result = _run_slurm_command(
                [
                    "sacctmgr",
                    "show",
                    "assoc",
                    "where",
                    f"cluster={cluster_name}",
                    f"user={username}",
                    "format=Cluster,Account,User,Partition,Qos,DefaultQOS,GrpTRESMins,Share,Comment",
                    "-n",
                    "-P",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            associations: List[Dict[str, str]] = []
            for line in assoc_result.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split("|", 8)
                if len(parts) < 9:
                    continue
                (
                    row_cluster,
                    row_account,
                    row_user,
                    row_partition,
                    row_qos,
                    row_default_qos,
                    row_grp_tres_mins,
                    row_share,
                    row_comment,
                ) = [part.strip() for part in parts]
                if (
                    row_cluster != cluster_name
                    or row_user != username
                    or not row_account
                ):
                    continue
                associations.append(
                    {
                        "account": row_account,
                        "partition": row_partition,
                        "qos": row_qos,
                        "default_qos": row_default_qos,
                        "grp_tres_mins": row_grp_tres_mins,
                        "share": row_share,
                        "comment": row_comment,
                    }
                )

            default_account: Optional[str] = None
            admin_level: Optional[str] = None
            if associations:
                user_result = _run_slurm_command(
                    [
                        "sacctmgr",
                        "show",
                        "user",
                        f"name={username}",
                        "format=User,DefaultAccount,AdminLevel",
                        "-n",
                        "-P",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                for line in user_result.stdout.splitlines():
                    if not line.strip():
                        continue
                    parts = [part.strip() for part in line.split("|")]
                    if len(parts) >= 2 and parts[0] == username:
                        if self._is_valid_slurm_name(parts[1]):
                            default_account = parts[1]
                        if len(parts) >= 3 and parts[2] and parts[2].lower() != "none":
                            admin_level = parts[2]
                        break

            return {
                "username": username,
                "cluster": cluster_name,
                "default_account": default_account,
                "admin_level": admin_level,
                "associations": associations,
            }
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"读取 Slurm 用户 {username} 关联快照失败: {e}")
            return None

    def restore_user_associations(self, snapshot: Optional[Dict]) -> bool:
        """按快照完整恢复用户的 Slurm 关联、默认账户及属性。"""
        if not isinstance(snapshot, dict):
            return False
        username = str(snapshot.get("username") or "").strip()
        cluster_name = (
            str(snapshot.get("cluster") or "").strip()
            or self._configured_cluster_name()
        )
        associations = snapshot.get("associations")
        if (
            not cluster_name
            or not self._is_valid_slurm_name(username)
            or not isinstance(associations, list)
        ):
            return False
        if not associations:
            return True

        default_account_raw = str(snapshot.get("default_account") or "").strip()
        default_account = (
            default_account_raw
            if self._is_valid_slurm_name(default_account_raw)
            else None
        )
        admin_level = str(snapshot.get("admin_level") or "").strip()

        ordered = sorted(
            associations,
            key=lambda item: (
                0 if default_account and item.get("account") == default_account else 1,
                0 if not item.get("partition") else 1,
            ),
        )

        all_ok = True
        default_account_applied = False
        for index, assoc in enumerate(ordered):
            if not isinstance(assoc, dict):
                all_ok = False
                continue
            account = str(assoc.get("account") or "").strip()
            partition = str(assoc.get("partition") or "").strip()
            if not self._is_valid_slurm_name(account) or (
                partition and not self._is_valid_slurm_name(partition)
            ):
                all_ok = False
                continue

            args = [
                "sacctmgr",
                "-i",
                "add",
                "user",
                f"name={username}",
                f"cluster={cluster_name}",
                f"account={account}",
            ]
            if default_account and index == 0 and account == default_account:
                args.append(f"defaultaccount={default_account}")
                default_account_applied = True
            if partition:
                args.append(f"partition={partition}")
            qos = str(assoc.get("qos") or "").strip()
            if qos:
                args.append(f"qos={qos}")
            default_qos = str(assoc.get("default_qos") or "").strip()
            if default_qos:
                args.append(f"defaultqos={default_qos}")
            grp_tres_mins = str(assoc.get("grp_tres_mins") or "").strip()
            if grp_tres_mins:
                args.append(f"GrpTRESMins={grp_tres_mins}")
            share = str(assoc.get("share") or "").strip()
            if share and share.lower() != "parent":
                args.append(f"fairshare={share}")
            comment = str(assoc.get("comment") or "").strip()
            if comment:
                args.append(f"comment={comment}")

            try:
                _run_slurm_command(
                    args, capture_output=True, text=True, check=True
                )
            except SlurmServiceUnavailable:
                raise
            except Exception as e:
                print(
                    f"恢复 Slurm 关联 {username}/{account}"
                    f"{('/' + partition) if partition else ''} 失败: {e}"
                )
                all_ok = False

        if default_account and not default_account_applied:
            try:
                _run_slurm_command(
                    [
                        "sacctmgr",
                        "-i",
                        "modify",
                        "user",
                        "where",
                        f"name={username}",
                        f"cluster={cluster_name}",
                        "set",
                        f"defaultaccount={default_account}",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except SlurmServiceUnavailable:
                raise
            except Exception as e:
                print(f"恢复 Slurm 用户 {username} 默认账户失败: {e}")
                all_ok = False

        if admin_level and admin_level.lower() != "none":
            try:
                _run_slurm_command(
                    [
                        "sacctmgr",
                        "-i",
                        "modify",
                        "user",
                        "where",
                        f"name={username}",
                        "set",
                        f"AdminLevel={admin_level}",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except SlurmServiceUnavailable:
                raise
            except Exception as e:
                print(f"恢复 Slurm 用户 {username} 管理员级别失败: {e}")
                all_ok = False

        return all_ok

    def remove_user_account(self, username: str) -> bool:
        """从 Slurm 账户系统删除用户

        Args:
            username: 用户名
        """
        cluster_name = self._configured_cluster_name()
        if cluster_name is None or not self._is_valid_slurm_name(username):
            return False

        try:
            # 使用 sacctmgr 删除用户账户
            # -i: 立即执行,不需要确认
            result = _run_slurm_command(
                [
                    "sacctmgr",
                    "-i",
                    "delete",
                    "user",
                    f"name={username}",
                    f"cluster={cluster_name}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            print(f"Slurm 删除用户 {username} 成功: {result.stdout}")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"Slurm 删除用户失败: {e}")
            return False

    # ==================== 节点管理方法 ====================

    def get_node_detail(self, node_name: str) -> Optional[Dict]:
        """获取节点详细信息

        Args:
            node_name: 节点名称
        """
        try:
            result = _run_slurm_command(
                ['scontrol', 'show', 'node', node_name],
                capture_output=True,
                text=True,
                check=True
            )

            output = result.stdout.strip()
            if not output or 'Invalid node name' in output:
                return None

            # 解析 key=value 格式的输出
            detail = {}
            patterns = {
                'NodeName': r'NodeName=(\S+)',
                'State': r'State=(\S+)',
                'CPUs': r'CPUTot=(\d+)',
                'AllocCPUs': r'CPUAlloc=(\d+)',
                'RealMemory': r'RealMemory=(\d+)',
                'AllocMem': r'AllocMem=(\d+)',
                'Partitions': r'Partitions=(\S+)',
                'OS': r'OS=(\S+)',
                'Arch': r'Arch=(\S+)',
                'Gres': r'Gres=(\S+)',
                'Reason': r'Reason=(.+?)(?=\n\s+\w+=|\Z)'
            }

            for key, pattern in patterns.items():
                match = re.search(pattern, output, re.MULTILINE | re.DOTALL)
                if match:
                    detail[key] = match.group(1).strip()

            return detail
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"获取节点详情失败: {e}")
            return None

    def update_node_state(self, node_name: str, state: str, reason: Optional[str] = None) -> bool:
        """更新节点状态

        Args:
            node_name: 节点名称
            state: 目标状态 (DRAIN, RESUME, DOWN, etc.)
            reason: 状态变更原因
        """
        try:
            cmd = ['scontrol', 'update', f'NodeName={node_name}', f'State={state}']
            if reason:
                cmd.append(f'Reason="{reason}"')

            result = _run_slurm_command(
                cmd,
                capture_output=True,
                text=True,
                check=True
            )
            print(f"更新节点 {node_name} 状态为 {state} 成功")
            return True
        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"更新节点状态失败: {e}")
            return False

    def drain_node(self, node_name: str, reason: str = "管理员手动下线") -> bool:
        """下线节点（设置为 DRAIN 状态）

        Args:
            node_name: 节点名称
            reason: 下线原因
        """
        return self.update_node_state(node_name, 'DRAIN', reason)

    def resume_node(self, node_name: str) -> bool:
        """恢复节点上线（设置为 RESUME 状态）

        Args:
            node_name: 节点名称
        """
        return self.update_node_state(node_name, 'RESUME')

    def add_node_config(self, node_name: str, cpus: int, **kwargs) -> bool:
        """添加节点到配置文件

        Args:
            node_name: 节点名称
            cpus: CPU 数量
            **kwargs: 其他节点参数 (boards, sockets_per_board, cores_per_socket, etc.)
        """
        return self.node_config_mgr.add_node(node_name, cpus, **kwargs)

    def update_node_config(self, node_name: str, **kwargs) -> bool:
        """更新节点配置

        Args:
            node_name: 节点名称
            **kwargs: 要更新的节点参数
        """
        return self.node_config_mgr.update_node(node_name, **kwargs)

    def delete_node_config(self, node_name: str) -> bool:
        """从配置文件删除节点

        Args:
            node_name: 节点名称

        Raises:
            ValueError: 如果节点正在被分区使用
        """
        # 检查节点是否被分区使用
        partitions_using_node = self._check_node_in_partitions(node_name)
        if partitions_using_node:
            partition_names = ', '.join(partitions_using_node)
            error_msg = f"无法删除节点 {node_name}: 该节点正在被以下分区使用: {partition_names}。请先从这些分区中移除该节点。"
            print(error_msg)
            raise ValueError(error_msg)

        return self.node_config_mgr.delete_node(node_name)

    def _check_node_in_partitions(self, node_name: str) -> List[str]:
        """检查节点是否被任何分区使用

        Args:
            node_name: 节点名称

        Returns:
            使用该节点的分区名称列表
        """
        partitions = self.config_mgr.read_partitions()
        using_partitions = []

        for partition in partitions:
            nodes_str = partition.get('nodes', '')
            if not nodes_str:
                continue

            # 检查节点是否在节点列表中
            # 支持格式: node12, node[12-21], node12,node13
            if self._is_node_in_range(node_name, nodes_str):
                using_partitions.append(partition['name'])

        return using_partitions

    def _is_node_in_range(self, node_name: str, nodes_str: str) -> bool:
        """检查节点名称是否在节点范围字符串中

        Args:
            node_name: 节点名称，如 "node12"
            nodes_str: 节点范围字符串，如 "node[12-21,23]" 或 "node12,node13"

        Returns:
            True 如果节点在范围内
        """
        # 简单的逗号分隔列表
        if ',' in nodes_str and '[' not in nodes_str:
            return node_name in [n.strip() for n in nodes_str.split(',')]

        # 范围表达式，如 node[12-21,23]
        if '[' in nodes_str and ']' in nodes_str:
            # 提取前缀和范围部分
            import re
            match = re.match(r'([a-zA-Z]+)\[([\d,-]+)\]', nodes_str)
            if match:
                prefix = match.group(1)
                ranges = match.group(2)

                # 检查节点名称是否匹配前缀
                if not node_name.startswith(prefix):
                    return False

                # 提取节点编号
                node_num_str = node_name[len(prefix):]
                if not node_num_str.isdigit():
                    return False
                node_num = int(node_num_str)

                # 检查编号是否在范围内
                for range_part in ranges.split(','):
                    if '-' in range_part:
                        # 范围：12-21
                        start, end = map(int, range_part.split('-'))
                        if start <= node_num <= end:
                            return True
                    else:
                        # 单个数字：23
                        if int(range_part) == node_num:
                            return True
                return False

        # 单个节点名称
        return node_name == nodes_str.strip()

    def get_node_from_config(self, node_name: str) -> Optional[Dict]:
        """从配置文件获取节点信息

        Args:
            node_name: 节点名称
        """
        return self.node_config_mgr.get_node(node_name)

    def list_nodes_from_config(self) -> List[Dict]:
        """从配置文件列出所有节点"""
        return self.node_config_mgr.read_nodes()

    def read_job_output(
        self,
        job_id: str,
        file_type: str,
        max_lines: int = 1000,
        max_bytes: Optional[int] = None,
        allowed_roots: Optional[List[str]] = None,
        job_detail: Optional[Dict] = None,
    ) -> Dict:
        """读取作业输出文件内容

        Args:
            job_id: 作业ID
            file_type: 文件类型 ('stdout' 或 'stderr')
            max_lines: 最多读取的行数,默认1000行
            max_bytes: 最多从文件尾部读取的字节数

        Returns:
            包含文件内容和元数据的字典
        """
        try:
            # 获取作业详情以获得文件路径
            job_detail = job_detail or self.get_job_detail(job_id)
            if not job_detail:
                return {
                    'success': False,
                    'error': '作业不存在',
                    'content': None
                }

            # 获取文件路径
            file_path_key = 'StdOut' if file_type == 'stdout' else 'StdErr'
            file_path = job_detail.get(file_path_key)

            if not file_path or file_path == 'N/A':
                return {
                    'success': False,
                    'error': f'{file_type} 文件路径未配置',
                    'content': None
                }

            resolved_path = Path(file_path).expanduser().resolve(strict=False)
            resolved_roots = []
            for root in allowed_roots or []:
                resolved_root = Path(root).expanduser().resolve(strict=False)
                if resolved_root != Path(resolved_root.anchor):
                    resolved_roots.append(resolved_root)

            if not any(
                resolved_path == root or root in resolved_path.parents
                for root in resolved_roots
            ):
                return {
                    'success': False,
                    'forbidden': True,
                    'error': '作业输出文件不在允许读取的目录内',
                    'content': None,
                }

            # 检查文件是否存在
            if not resolved_path.is_file():
                return {
                    'success': False,
                    'error': f'文件不存在: {resolved_path}',
                    'content': None
                }

            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(resolved_path, flags)
            opened_stat = os.fstat(descriptor)
            try:
                current_path = resolved_path.resolve(strict=True)
                current_stat = current_path.stat()
                still_allowed = any(
                    current_path == root or root in current_path.parents
                    for root in resolved_roots
                )
                same_file = (
                    opened_stat.st_dev == current_stat.st_dev
                    and opened_stat.st_ino == current_stat.st_ino
                )
                if not still_allowed or not same_file:
                    os.close(descriptor)
                    return {
                        'success': False,
                        'forbidden': True,
                        'error': '作业输出文件路径在读取期间发生变化',
                        'content': None,
                    }
            except SlurmServiceUnavailable:
                raise
            except Exception:
                os.close(descriptor)
                raise

            file_size = opened_stat.st_size
            max_lines = max(1, min(int(max_lines), 10_000))
            if max_bytes is None:
                max_bytes = _configured_job_output_max_bytes()
            else:
                max_bytes = max(1, min(int(max_bytes), MAX_JOB_OUTPUT_MAX_BYTES))

            with os.fdopen(descriptor, "rb") as output:
                tail = _read_output_tail(
                    output,
                    file_size,
                    max_lines,
                    max_bytes,
                )

            return {
                'success': True,
                'content': tail["content"],
                'file_path': str(resolved_path),
                'file_size': file_size,
                'lines_read': tail["lines_read"],
                'bytes_read': tail["bytes_read"],
                'max_lines': max_lines,
                'max_bytes': max_bytes,
                'truncated': (
                    tail["truncated_by_lines"] or tail["truncated_by_bytes"]
                ),
                'truncated_by_lines': tail["truncated_by_lines"],
                'truncated_by_bytes': tail["truncated_by_bytes"],
            }

        except SlurmServiceUnavailable:
            raise
        except Exception as e:
            print(f"读取作业输出文件失败: {e}")
            log_current_exception("读取作业输出文件失败的调用栈")
            return {
                'success': False,
                'error': f'读取文件失败: {str(e)}',
                'content': None
            }
