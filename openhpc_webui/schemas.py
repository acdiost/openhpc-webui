"""Request models used by the HTTP API."""

import re

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator


_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_LDAP_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class JobPriorityUpdate(BaseModel):
    # UINT32_MAX is Slurm's NO_VAL sentinel, not an explicit priority update.
    priority: int = Field(..., strict=True, ge=0, le=4294967294)


def validate_ldap_identifier(value: str) -> str:
    """Validate a POSIX/LDAP account identifier accepted by the API."""
    if not _LDAP_IDENTIFIER_PATTERN.fullmatch(value):
        raise ValueError("账户标识符只能包含字母、数字、点、下划线和连字符")
    return value


class UserContactFields(BaseModel):
    """Optional account contact attributes shared by create and update payloads."""

    phone: Optional[str] = Field(None, max_length=64)
    email: Optional[str] = Field(None, max_length=254)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if any(ord(character) < 32 for character in value):
            raise ValueError("联系方式不能包含控制字符")
        return value.strip()

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        if value and not _EMAIL_PATTERN.fullmatch(value):
            raise ValueError("邮箱格式无效")
        return value


class LoginRequest(BaseModel):
    username: str
    password: str


class UserCreate(UserContactFields):
    username: str
    sn: Optional[str] = Field(None, max_length=128)
    uid: int
    gid: int
    home: str
    shell: str = "/bin/bash"
    password: Optional[str] = None
    is_admin: bool = False
    storage_quota_gb: Optional[float] = None

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        return validate_ldap_identifier(value)


class UserUpdate(UserContactFields):
    gid: Optional[int] = None
    home: Optional[str] = None
    shell: Optional[str] = None
    password: Optional[str] = None
    sn: Optional[str] = Field(None, max_length=128)
    is_admin: Optional[bool] = None


class UserQuotaUpdate(BaseModel):
    """独立修改用户存储配额；0 或 null 表示不限制。"""

    storage_quota_gb: Optional[float] = 0


class GroupCreate(BaseModel):
    name: str
    gid: int
    description: Optional[str] = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_ldap_identifier(value)


class GroupUpdate(BaseModel):
    gid: Optional[int] = None
    description: Optional[str] = None


class GroupMemberUpdate(BaseModel):
    username: str
    group_name: str

    @field_validator("username", "group_name")
    @classmethod
    def validate_identifiers(cls, value: str) -> str:
        return validate_ldap_identifier(value)


class AccountCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    organization: Optional[str] = ""


class AccountUpdate(BaseModel):
    description: Optional[str] = None
    organization: Optional[str] = None


class AccountTRESMinutesUpdate(BaseModel):
    """设置账户级 CPU/GPU TRES 分钟上限。"""

    cpu_minutes: Optional[int] = Field(None, ge=0)
    gpu_minutes: Optional[int] = Field(None, ge=0)
    comment: Optional[str] = Field(None, max_length=478)


class QosCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    priority: Optional[int] = Field(0, ge=0)
    max_wall: Optional[str] = None
    max_jobs_pu: Optional[int] = Field(None, ge=0)
    max_submit_jobs_pu: Optional[int] = Field(None, ge=0)
    max_tres_pu: Optional[str] = None
    max_jobs_pa: Optional[int] = Field(None, ge=0)
    max_submit_jobs_pa: Optional[int] = Field(None, ge=0)
    max_tres_pa: Optional[str] = None


class QosUpdate(BaseModel):
    """Omit a limit to keep it; explicitly send null to remove it."""

    description: Optional[str] = None
    priority: Optional[int] = Field(None, ge=0)
    max_wall: Optional[str] = None
    max_jobs_pu: Optional[int] = Field(None, ge=0)
    max_submit_jobs_pu: Optional[int] = Field(None, ge=0)
    max_tres_pu: Optional[str] = None
    max_jobs_pa: Optional[int] = Field(None, ge=0)
    max_submit_jobs_pa: Optional[int] = Field(None, ge=0)
    max_tres_pa: Optional[str] = None


class SlurmUserCreate(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    account: str = Field(..., min_length=1, max_length=64)


class SlurmUserUpdate(BaseModel):
    default_account: str = Field(..., min_length=1, max_length=64)


class AssocCreate(BaseModel):
    username: str
    account: str
    partition: Optional[str] = None
    qos: Optional[str] = None
    default_qos: Optional[str] = None


class AssocUpdate(BaseModel):
    partition: str = Field(..., max_length=64)
    qos: Optional[str] = Field(None, max_length=1024)
    default_qos: Optional[str] = Field(None, max_length=64)


class AssocTRESMinutesUpdate(BaseModel):
    cpu_minutes: Optional[int] = None
    gpu_minutes: Optional[int] = None
    partition: Optional[str] = None
    comment: Optional[str] = None


_PARTITION_MANAGED_KEYS = frozenset({
    "partitionname",
    "nodes",
    "default",
    "state",
    "allowgroups",
    "maxtime",
})
_PARTITION_EXTRA_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*=\S+$")


def _validate_partition_extra_params(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = " ".join(str(value).strip().split())
    if not normalized:
        return ""
    if len(normalized) > 2048:
        raise ValueError("自定义参数长度不能超过 2048 个字符")
    if "#" in normalized or any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        raise ValueError("自定义参数不能包含控制字符或 # 注释符号")
    seen = set()
    for token in normalized.split():
        if not _PARTITION_EXTRA_TOKEN_RE.fullmatch(token):
            raise ValueError(f"自定义参数格式无效，需为 Key=Value 形式：{token}")
        key = token.partition("=")[0]
        key_lower = key.lower()
        if key_lower in _PARTITION_MANAGED_KEYS:
            raise ValueError(f"自定义参数不能重复包含表单已有字段：{key}")
        if key_lower in seen:
            raise ValueError(f"自定义参数存在重复键：{key}")
        seen.add(key_lower)
    return normalized


class PartitionCreate(BaseModel):
    name: str
    nodes: str
    default: Optional[bool] = False
    state: Optional[str] = "UP"
    max_time: Optional[str] = None
    allow_groups: Optional[str] = None
    extra_params: Optional[str] = None

    @field_validator("extra_params")
    @classmethod
    def validate_extra_params(cls, value: Optional[str]) -> Optional[str]:
        return _validate_partition_extra_params(value)


class PartitionUpdate(BaseModel):
    state: Optional[str] = None
    max_time: Optional[str] = None
    allow_groups: Optional[str] = None
    nodes: Optional[str] = None
    default: Optional[bool] = None
    extra_params: Optional[str] = None

    @field_validator("extra_params")
    @classmethod
    def validate_extra_params(cls, value: Optional[str]) -> Optional[str]:
        return _validate_partition_extra_params(value)


class NodeConfigFields(BaseModel):
    node_addr: Optional[str] = None
    parameters: Optional[str] = None
    state: Optional[str] = None

    @field_validator("node_addr", "parameters", "state")
    @classmethod
    def validate_config_token(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and any(
            char.isspace() or ord(char) < 32 or ord(char) == 127
            or char in "#\"'\\" for char in value
        ):
            raise ValueError("节点配置字段不能包含空白、控制字符、注释或引号")
        return value


class NodeCreate(NodeConfigFields):
    name: str
    cpus: int
    boards: Optional[int] = 1
    sockets_per_board: Optional[int] = 1
    cores_per_socket: Optional[int] = 1
    threads_per_core: Optional[int] = 1
    real_memory: Optional[int] = None
    gres: Optional[str] = None


class NodeUpdate(NodeConfigFields):
    cpus: Optional[int] = None
    boards: Optional[int] = None
    sockets_per_board: Optional[int] = None
    cores_per_socket: Optional[int] = None
    threads_per_core: Optional[int] = None
    real_memory: Optional[int] = None
    gres: Optional[str] = None


class NodeStateUpdate(BaseModel):
    state: str
    reason: Optional[str] = None


class AdminUserRequest(BaseModel):
    username: str


class UserCreditRequest(BaseModel):
    account: Optional[str] = None
    partition: Optional[str] = None
    cpu_hours: Optional[float] = None
    gpu_hours: Optional[float] = None
    hours: Optional[float] = None
    reason: Optional[str] = None
    comment: Optional[str] = None
    # Deprecated compatibility alias. New clients should send comment.
    note: Optional[str] = None
    effective_date: Optional[str] = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class SystemSettingsUpdate(BaseModel):
    ldap_uri: Optional[str] = Field(None, max_length=2048)
    ldap_base_dn: Optional[str] = Field(None, max_length=1024)
    ldap_bind_dn: Optional[str] = Field(None, max_length=1024)
    ldap_bind_password: Optional[str] = Field(None, max_length=4096)
    ldap_port: Optional[int] = Field(None, ge=1, le=65535)
    ldap_use_ssl: Optional[bool] = None
    slurm_cluster_name: Optional[str] = Field(None, max_length=64)
    slurm_default_account: Optional[str] = Field(None, max_length=64)
    slurm_config_dir: Optional[str] = Field(None, max_length=4096)
    authorized: Optional[bool] = None
    session_https_only: Optional[bool] = None
    secret_key: Optional[str] = Field(None, max_length=4096)
    login_max_failed_attempts: Optional[int] = Field(None, ge=1, le=100)
    login_lockout_minutes: Optional[int] = Field(None, ge=1, le=10080)
    file_upload_max_mb: Optional[int] = Field(None, ge=1, le=1048576)
    file_edit_max_kb: Optional[int] = Field(None, ge=1, le=1048576)
    job_output_allowed_roots: Optional[str] = Field(None, max_length=16384)
    nfs_quota_fs: Optional[str] = Field(None, max_length=4096)
    terminal_enabled: Optional[bool] = None
    terminal_idle_minutes: Optional[int] = Field(None, ge=1, le=10080)
    terminal_max_sessions: Optional[int] = Field(None, ge=1, le=100)
    log_level: Optional[str] = Field(None, max_length=16)


class SetupRequest(BaseModel):
    setup_token: str = Field(..., min_length=32, max_length=256)
    identity_backend: Literal["system", "ldap"] = "system"
    ldap_uri: Optional[str] = Field(None, max_length=2048)
    ldap_base_dn: Optional[str] = Field(None, max_length=1024)
    ldap_bind_dn: Optional[str] = Field(None, max_length=1024)
    ldap_bind_password: Optional[str] = Field(None, max_length=4096)
    ldap_port: int = Field(389, ge=1, le=65535)
    ldap_use_ssl: bool = False
    slurm_cluster_name: str = Field(..., min_length=1, max_length=64)
    slurm_default_account: str = Field(..., min_length=1, max_length=64)
    slurm_config_dir: str = Field("/etc/slurm", min_length=1, max_length=4096)
    admin_username: str = Field(..., min_length=1, max_length=64)
    session_https_only: bool = False


class LDAPTestConnectionRequest(BaseModel):
    ldap_uri: str = Field("", max_length=2048)
    ldap_base_dn: str = Field("", max_length=1024)
    ldap_port: Optional[int] = Field(None, ge=1, le=65535)
    ldap_bind_dn: str = Field("", max_length=1024)
    ldap_bind_password: Optional[str] = Field(None, max_length=4096)
    ldap_use_ssl: bool = False


class TerminalAISettingsUpdate(BaseModel):
    enabled: bool = False
    provider: str = Field("deepseek", max_length=32)
    base_url: str = Field("", max_length=2048)
    model: str = Field("", max_length=256)
    api_key: Optional[str] = Field(None, max_length=4096)
    clear_api_key: bool = False
    timeout_seconds: int = Field(60, ge=5, le=300)


class TerminalAIFetchModelsRequest(BaseModel):
    provider: str = Field("deepseek", max_length=32)
    base_url: str = Field("", max_length=2048)
    api_key: Optional[str] = Field(None, max_length=4096)
    clear_api_key: bool = False
    timeout_seconds: int = Field(15, ge=5, le=120)


class TerminalAIEndpointUpdate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    provider: str = Field(..., min_length=1, max_length=32)
    base_url: str = Field(..., min_length=1, max_length=2048)


class TerminalAnnouncementSettingsUpdate(BaseModel):
    enabled: bool = False
    message: str = Field("", max_length=2000)
    text_color: str = Field("#92400e", pattern=r"^#[0-9a-fA-F]{6}$")
    background_color: str = Field("#fef3c7", pattern=r"^#[0-9a-fA-F]{6}$")
    bold: bool = True


class FileDirectoryCreate(BaseModel):
    path: str = Field("/", max_length=4096)
    name: str = Field(..., min_length=1, max_length=255)


class FileRenameRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    new_name: str = Field(..., min_length=1, max_length=255)


class FileContentUpdate(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    content: str


class FileSbatchSubmitRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)


class FileExtractRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    into_subdir: bool = True
