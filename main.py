
import re
import json
import os
import time
from datetime import datetime
from typing import Dict, Set, Optional, Tuple, Any
from dataclasses import dataclass, field

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import AstrBotConfig, logger


GROUP_NAME_PATTERN = re.compile(r"^\((\d+)\)\s*(.+)$")
CHANGE_GROUP_NAME_PATTERN = re.compile(r"^改群名\s+(.+)$")
SET_GROUP_ID_PATTERN = re.compile(r"^设置群名ID\s+(\d+)$")
FIVE_DIGIT_PATTERN = re.compile(r"(?<!\d)(\d{5})(?!\d)")

MAX_GROUP_NAME_LENGTH = 50
RATE_LIMIT_SECONDS = 5
MAX_LOG_SIZE_MB = 10


@dataclass
class RateLimiter:
    last_call: float = 0.0
    call_count: int = 0


@dataclass
class PluginState:
    enabled_groups: Set[str] = field(default_factory=set)
    group_names_cache: Dict[str, str] = field(default_factory=dict)
    rate_limiters: Dict[str, RateLimiter] = field(default_factory=dict)


@register(
    "astrbot_plugin_change_group_name",
    "慵懒午睡",
    "白名单群聊自动修改群名称插件",
    "1.0.0",
    "https://github.com/mzkbot/astrbot_plugin_change_group_name",
)
class ChangeGroupNamePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._data_dir: str = ""
        self._log_file_path: str = ""
        self._access_log_path: str = ""
        self._state_file_path: str = ""
        self._state: PluginState = PluginState()
        self._admin_ids_cache: Set[str] = set()
        self._whitelist_cache: Set[str] = set()
        self._config_cache: Dict[str, Any] = {}
        self._initialized = False

    @filter.on_astrbot_loaded()
    async def initialize(self):
        self._init_paths()
        self._load_config_cache()
        self._load_state()
        self._initialized = True
        logger.info("自动修改群名称插件已初始化")

    def _init_paths(self):
        self._data_dir = os.path.join("data", "change_group_name")
        if not os.path.exists(self._data_dir):
            os.makedirs(self._data_dir)
        self._log_file_path = os.path.join(self._data_dir, "change_log.jsonl")
        self._access_log_path = os.path.join(self._data_dir, "access_log.jsonl")
        self._state_file_path = os.path.join(self._data_dir, "state.json")

    def _load_config_cache(self):
        self._admin_ids_cache = {
            str(aid).strip()
            for aid in self.config.get("admin_ids", [])
            if str(aid).strip()
        }
        self._whitelist_cache = {
            str(gid).strip()
            for gid in self.config.get("whitelist_groups", [])
            if str(gid).strip()
        }
        self._config_cache = {
            "prevent_duplicate": self.config.get("prevent_duplicate", True),
            "log_enabled": self.config.get("log_enabled", True),
        }
        logger.info(f"已加载配置 - 管理员数: {len(self._admin_ids_cache)}, 白名单群数: {len(self._whitelist_cache)}")
        if self._whitelist_cache:
            logger.debug(f"白名单群聊: {self._whitelist_cache}")

    def _load_state(self):
        if os.path.exists(self._state_file_path):
            try:
                with open(self._state_file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._state.enabled_groups = set(data.get("enabled_groups", []))
                    self._state.group_names_cache = data.get("group_names_cache", {})
                logger.info(f"已加载插件状态，启用群数: {len(self._state.enabled_groups)}")
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"加载插件状态失败: {e}")

    def _save_state(self):
        try:
            with open(self._state_file_path, "w", encoding="utf-8") as f:
                json.dump({
                    "enabled_groups": list(self._state.enabled_groups),
                    "group_names_cache": self._state.group_names_cache,
                }, f, ensure_ascii=False, indent=2)
        except IOError as e:
            logger.error(f"保存插件状态失败: {e}")

    def _is_admin_user(self, user_id: str) -> bool:
        if not self._admin_ids_cache:
            logger.warning("未配置管理员ID列表")
            return False
        user_id_str = str(user_id).strip()
        result = user_id_str in self._admin_ids_cache
        if not result:
            logger.debug(f"用户 {user_id_str} 不是管理员，管理员列表: {self._admin_ids_cache}")
        return result

    def _is_in_whitelist(self, group_id: str) -> bool:
        if not self._whitelist_cache:
            return True
        group_id_str = str(group_id).strip()
        result = group_id_str in self._whitelist_cache
        if not result:
            logger.debug(f"群 {group_id_str} 不在白名单中，白名单: {self._whitelist_cache}")
        return result

    def _check_rate_limit(self, group_id: str) -> bool:
        now = time.time()
        limiter = self._state.rate_limiters.get(group_id)
        if limiter is None:
            self._state.rate_limiters[group_id] = RateLimiter(last_call=now, call_count=1)
            return True
        if now - limiter.last_call < RATE_LIMIT_SECONDS:
            limiter.call_count += 1
            return False
        limiter.last_call = now
        limiter.call_count = 1
        return True

    def _sanitize_group_name(self, name: str) -> str:
        sanitized = name.strip()
        sanitized = re.sub(r'[\x00-\x1f\x7f]', '', sanitized)
        if len(sanitized) > MAX_GROUP_NAME_LENGTH:
            sanitized = sanitized[:MAX_GROUP_NAME_LENGTH]
        return sanitized

    def _check_already_has_code(self, group_name: str, code: str) -> bool:
        if not group_name:
            return False
        match = GROUP_NAME_PATTERN.match(group_name)
        if match:
            existing_code = match.group(1)
            return existing_code == code
        return False

    def _validate_group_name_format(self, group_name: str) -> Tuple[bool, Optional[str], Optional[str]]:
        if not group_name:
            return False, None, None
        match = GROUP_NAME_PATTERN.match(group_name)
        if match:
            return True, match.group(1), match.group(2).strip()
        return False, None, None

    def _format_group_name(self, id_code: str, name: str) -> str:
        formatted = f"({id_code}) {name}"
        return self._sanitize_group_name(formatted)

    def _extract_five_digit_code(self, message: str) -> Optional[str]:
        match = FIVE_DIGIT_PATTERN.search(message)
        return match.group(1) if match else None

    def _log_operation(self, group_id: str, old_name: str, new_name: str,
                       code: str, success: bool, operator_id: str = "",
                       operation_type: str = "auto", error_msg: str = ""):
        if not self._config_cache.get("log_enabled", True):
            return
        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "group_id": group_id,
            "old_name": old_name,
            "new_name": new_name,
            "code": code,
            "success": success,
            "operator_id": operator_id,
            "operation_type": operation_type,
            "error": error_msg,
        }
        try:
            self._rotate_log_if_needed(self._log_file_path)
            with open(self._log_file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        except IOError as e:
            logger.error(f"写入操作日志失败: {e}")

    def _log_attempt(self, user_id: str, group_id: str, action: str,
                     success: bool, error_msg: str = ""):
        if not self._config_cache.get("log_enabled", True):
            return
        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "user_id": user_id,
            "group_id": group_id,
            "action": action,
            "success": success,
            "error": error_msg,
        }
        try:
            with open(self._access_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        except IOError as e:
            logger.error(f"写入访问日志失败: {e}")

    def _rotate_log_if_needed(self, log_path: str):
        try:
            if os.path.exists(log_path):
                size_mb = os.path.getsize(log_path) / (1024 * 1024)
                if size_mb > MAX_LOG_SIZE_MB:
                    backup_path = f"{log_path}.{datetime.now().strftime('%Y%m%d%H%M%S')}.bak"
                    os.rename(log_path, backup_path)
                    logger.info(f"日志文件已轮转: {backup_path}")
        except OSError as e:
            logger.error(f"日志轮转失败: {e}")

    async def _get_group_name(self, event: AstrMessageEvent, group_id: str) -> Optional[str]:
        if event.get_platform_name() != "aiocqhttp":
            logger.warning(f"不支持的平台: {event.get_platform_name()}，当前仅支持 aiocqhttp")
            return None

        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
        if not isinstance(event, AiocqhttpMessageEvent):
            logger.warning(f"事件类型不匹配: {type(event).__name__}")
            return None

        try:
            group_id_int = int(group_id)
        except (ValueError, TypeError) as e:
            logger.error(f"群ID格式错误: '{group_id}' 不是有效的数字, {e}")
            return None

        try:
            client = event.bot
            if client is None:
                logger.error("Bot客户端为空，无法调用API")
                return None

            if not hasattr(client, 'api') or client.api is None:
                logger.error("Bot API接口未初始化")
                return None

            result = await client.api.call_action("get_group_info", group_id=group_id_int)

            if result is None:
                logger.error(f"API返回空结果，群 {group_id} 可能不存在或机器人未加入该群")
                return None

            if isinstance(result, dict):
                if "data" in result:
                    data = result.get("data", {})
                elif "group_name" in result:
                    data = result
                else:
                    logger.error(f"API返回格式异常: {result}")
                    return None
            else:
                logger.error(f"API返回格式异常，期望dict: {type(result)}")
                return None

            group_name = data.get("group_name", "")

            if not group_name:
                logger.warning(f"群 {group_id} 存在但名称为空")

            return group_name

        except Exception as e:
            error_msg = str(e)
            if "group not found" in error_msg.lower() or "找不到群" in error_msg:
                logger.error(f"群 {group_id} 不存在或机器人未加入该群")
            elif "permission" in error_msg.lower() or "权限" in error_msg:
                logger.error(f"机器人没有获取群 {group_id} 信息的权限")
            elif "timeout" in error_msg.lower() or "timed out" in error_msg.lower():
                logger.error(f"获取群 {group_id} 信息超时，网络可能不稳定")
            elif "network" in error_msg.lower() or "网络" in error_msg:
                logger.error(f"网络错误，无法获取群 {group_id} 信息: {error_msg}")
            else:
                logger.error(f"获取群 {group_id} 名称失败: {type(e).__name__}: {error_msg}")
            return None

    async def _set_group_name(self, event: AstrMessageEvent, group_id: str,
                               new_name: str) -> Tuple[bool, str]:
        try:
            if event.get_platform_name() != "aiocqhttp":
                return False, "不支持的平台"
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
            if not isinstance(event, AiocqhttpMessageEvent):
                return False, "不支持的平台类型"
            client = event.bot
            await client.api.call_action("set_group_name", group_id=int(group_id), group_name=new_name)
            return True, ""
        except ValueError as e:
            return False, f"参数错误: {e}"
        except Exception as e:
            error_msg = str(e).lower()
            if "权限" in error_msg or "permission" in error_msg:
                return False, "机器人没有修改群名称的权限"
            elif "网络" in error_msg or "timeout" in error_msg or "timed out" in error_msg:
                return False, "网络请求超时，请稍后重试"
            return False, f"修改失败: {e}"

    async def _handle_manual_change_group_name(self, event: AstrMessageEvent,
                                                 group_id: str, user_id: str,
                                                 new_name: str):
        if not self._is_admin_user(user_id):
            self._log_attempt(user_id, group_id, "manual_change", False, "非管理员用户")
            yield event.plain_result("权限不足：只有配置的管理员才能修改群名称")
            return

        sanitized_name = self._sanitize_group_name(new_name)
        is_valid, id_code, _ = self._validate_group_name_format(sanitized_name)
        if not is_valid:
            self._log_attempt(user_id, group_id, "manual_change", False, f"格式错误: {new_name}")
            yield event.plain_result(
                "群名称格式错误！\n"
                "正确格式: (ID) 群名称\n"
                "示例: (12345) 测试群\n"
                "注意: ID必须为数字，括号为英文半角括号"
            )
            return

        current_name = await self._get_group_name(event, group_id)
        if not current_name:
            self._log_attempt(user_id, group_id, "manual_change", False, "无法获取当前群名称")
            yield event.plain_result("无法获取当前群名称，请稍后重试")
            return

        success, error_msg = await self._set_group_name(event, group_id, sanitized_name)
        self._log_operation(
            group_id=group_id, old_name=current_name, new_name=sanitized_name,
            code=id_code, success=success, operator_id=user_id,
            operation_type="manual", error_msg=error_msg
        )
        self._log_attempt(user_id, group_id, "manual_change", success, error_msg if not success else "")

        if success:
            logger.info(f"管理员 {user_id} 修改群 {group_id} 名称: '{current_name}' -> '{sanitized_name}'")
            yield event.plain_result(f"群名称修改成功！\n原名称: {current_name}\n新名称: {sanitized_name}")
        else:
            yield event.plain_result(f"修改失败: {error_msg}")

    async def _handle_set_group_id(self, event: AstrMessageEvent, group_id: str,
                                    user_id: str, id_code: str):
        if not self._is_admin_user(user_id):
            self._log_attempt(user_id, group_id, "set_id", False, "非管理员用户")
            yield event.plain_result("权限不足：只有配置的管理员才能修改群名称")
            return

        current_name = await self._get_group_name(event, group_id)
        if not current_name:
            self._log_attempt(user_id, group_id, "set_id", False, "无法获取当前群名称")
            yield event.plain_result("无法获取当前群名称，请稍后重试")
            return

        is_valid, _, name_part = self._validate_group_name_format(current_name)
        base_name = name_part if is_valid else current_name
        new_name = self._format_group_name(id_code, base_name)

        success, error_msg = await self._set_group_name(event, group_id, new_name)
        self._log_operation(
            group_id=group_id, old_name=current_name, new_name=new_name,
            code=id_code, success=success, operator_id=user_id,
            operation_type="set_id", error_msg=error_msg
        )
        self._log_attempt(user_id, group_id, "set_id", success, error_msg if not success else "")

        if success:
            logger.info(f"管理员 {user_id} 设置群 {group_id} ID: {id_code}")
            yield event.plain_result(f"群名称ID设置成功！\n原名称: {current_name}\n新名称: {new_name}")
        else:
            yield event.plain_result(f"修改失败: {error_msg}")

    async def _handle_enable_auto_change(self, event: AstrMessageEvent, group_id: str, user_id: str):
        if not self._is_admin_user(user_id):
            self._log_attempt(user_id, group_id, "enable_auto", False, "非管理员用户")
            yield event.plain_result("权限不足：只有配置的管理员才能开启此功能")
            return

        if not self._is_in_whitelist(group_id):
            yield event.plain_result("当前群聊不在白名单中，无法开启此功能")
            return

        if group_id in self._state.enabled_groups:
            yield event.plain_result("自动修改群名称功能已经开启")
            return

        current_name = await self._get_group_name(event, group_id)
        if current_name:
            self._state.group_names_cache[group_id] = current_name

        self._state.enabled_groups.add(group_id)
        self._save_state()
        self._log_attempt(user_id, group_id, "enable_auto", True)

        logger.info(f"管理员 {user_id} 在群 {group_id} 开启自动修改群名称功能")
        yield event.plain_result("已开启自动修改群名称功能，当检测到包含5位数字的消息时，将自动修改群名称")

    async def _handle_disable_auto_change(self, event: AstrMessageEvent, group_id: str, user_id: str):
        if not self._is_admin_user(user_id):
            self._log_attempt(user_id, group_id, "disable_auto", False, "非管理员用户")
            yield event.plain_result("权限不足：只有配置的管理员才能关闭此功能")
            return

        if not self._is_in_whitelist(group_id):
            yield event.plain_result("当前群聊不在白名单中")
            return

        if group_id not in self._state.enabled_groups:
            yield event.plain_result("自动修改群名称功能已经关闭")
            return

        self._state.enabled_groups.discard(group_id)
        self._save_state()
        self._log_attempt(user_id, group_id, "disable_auto", True)

        logger.info(f"管理员 {user_id} 在群 {group_id} 关闭自动修改群名称功能")
        yield event.plain_result("已关闭自动修改群名称功能")

    async def _handle_check_status(self, event: AstrMessageEvent, group_id: str, user_id: str):
        if not self._is_admin_user(user_id):
            self._log_attempt(user_id, group_id, "check_status", False, "非管理员用户")
            yield event.plain_result("权限不足：只有配置的管理员才能查询状态")
            return

        in_whitelist = self._is_in_whitelist(group_id)
        enabled = group_id in self._state.enabled_groups
        cached_name = self._state.group_names_cache.get(group_id, "未记录")

        current_name = await self._get_group_name(event, group_id)
        is_valid, id_code, _ = self._validate_group_name_format(current_name or "")

        status_lines = [
            "群聊状态查询:",
            f"- 白名单状态: {'已加入' if in_whitelist else '未加入'}",
            f"- 自动修改功能: {'已开启' if enabled else '已关闭'}",
            f"- 记录的原始群名: {cached_name}",
            f"- 当前群名: {current_name or '未知'}",
            f"- 格式验证: {'符合(ID)格式' if is_valid else '不符合(ID)格式'}" + (f" (ID: {id_code})" if is_valid else ""),
        ]

        self._log_attempt(user_id, group_id, "check_status", True)
        yield event.plain_result("\n".join(status_lines))

    async def _handle_auto_change(self, event: AstrMessageEvent, group_id: str, code: str):
        if not self._check_rate_limit(group_id):
            logger.debug(f"群 {group_id} 触发频率限制，跳过本次修改")
            return

        current_name = await self._get_group_name(event, group_id)
        if not current_name:
            logger.warning(f"无法获取群 {group_id} 的名称")
            return

        if self._config_cache.get("prevent_duplicate", True):
            if self._check_already_has_code(current_name, code):
                logger.debug(f"群 {group_id} 名称已包含ID {code}，跳过修改")
                return

        if group_id not in self._state.group_names_cache:
            self._state.group_names_cache[group_id] = current_name

        original_name = self._state.group_names_cache[group_id]
        is_valid, _, name_part = self._validate_group_name_format(original_name)
        base_name = name_part if is_valid else original_name
        new_name = self._format_group_name(code, base_name)

        success, error_msg = await self._set_group_name(event, group_id, new_name)
        self._log_operation(
            group_id=group_id, old_name=current_name, new_name=new_name,
            code=code, success=success, operation_type="auto",
            error_msg=error_msg if not success else ""
        )

        if success:
            logger.info(f"群 {group_id} 名称自动修改: '{current_name}' -> '{new_name}'")
        else:
            logger.error(f"群 {group_id} 自动修改失败: {error_msg}")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent):
        """监听群消息，解析消息内容执行相应操作"""
        if not self._initialized:
            logger.warning("插件未初始化完成，跳过消息处理")
            return

        platform_name = event.get_platform_name()
        if platform_name != "aiocqhttp":
            return

        group_id = event.get_group_id()
        if not group_id:
            return

        message_str = event.message_str
        if not message_str:
            return

        user_id = event.get_sender_id()
        stripped_msg = message_str.strip()

        if stripped_msg in ("开启自动改群号", "关闭自动改群号", "查群号状态"):
            logger.info(f"[群名插件] 收到指令 '{stripped_msg}' - 群: {group_id}, 用户: {user_id}")

        if stripped_msg.startswith("改群名 "):
            match = CHANGE_GROUP_NAME_PATTERN.match(stripped_msg)
            if match:
                async for result in self._handle_manual_change_group_name(
                    event, group_id, user_id, match.group(1).strip()
                ):
                    yield result
            return

        if stripped_msg.startswith("设置群名ID "):
            match = SET_GROUP_ID_PATTERN.match(stripped_msg)
            if match:
                async for result in self._handle_set_group_id(
                    event, group_id, user_id, match.group(1)
                ):
                    yield result
            return

        if stripped_msg == "开启自动改群号":
            async for result in self._handle_enable_auto_change(event, group_id, user_id):
                yield result
            return

        if stripped_msg == "关闭自动改群号":
            async for result in self._handle_disable_auto_change(event, group_id, user_id):
                yield result
            return

        if stripped_msg == "查群号状态":
            async for result in self._handle_check_status(event, group_id, user_id):
                yield result
            return

        if not self._is_in_whitelist(group_id):
            return

        if group_id not in self._state.enabled_groups:
            return

        code = self._extract_five_digit_code(message_str)
        if code:
            await self._handle_auto_change(event, group_id, code)

    async def terminate(self):
        self._save_state()
        logger.info("自动修改群名称插件已卸载")
