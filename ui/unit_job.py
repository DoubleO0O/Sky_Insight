"""One bounded request from the GUI. No command strings or arbitrary D-Bus targets."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autostart import DesktopEntries
from services import Manager, Refused


def dispatch(request):
    scope = request["scope"]
    provider = DesktopEntries() if scope == "desktop" else Manager(scope)
    match request["method"]:
        case "list":
            return {"items": provider.list()}
        case "detail":
            return {"item": provider.detail(request["name"])}
        case "apply":
            return {"item": provider.perform(request["expected"], request["action"])}
        case _:
            raise Refused("未知的服务操作")


def main():
    from gi.repository import Gio, GLib

    try:
        reply = dispatch(json.load(sys.stdin))
    except Refused as exc:
        reply = {"error": str(exc)}
    except PermissionError:
        reply = {"error": "当前用户没有权限，其他监控仍可使用"}
    except GLib.Error as exc:
        code = (Gio.DBusError.get_remote_error(exc) or "").split(".")[-1]
        if code in (
            "AccessDenied",
            "InteractiveAuthorizationRequired",
            "NotAuthorized",
            "AuthFailed",
        ):
            message = "系统未授权或已取消，请检查服务状态。实时监控不受影响。"
        elif code in ("NameHasNoOwner", "ServiceUnknown", "Disconnected"):
            message = "此会话没有可用的 systemd 服务管理器"
        elif code in ("NoSuchUnit", "UnitMasked", "NoSuchUnitFile"):
            message = "目标不存在或已被屏蔽，请刷新服务列表"
        elif code in ("TransactionIsDestructive", "UnitExists", "JobTypeNotApplicable"):
            message = "与已有任务冲突或不支持此操作，未替换其他任务"
        else:
            message = "无法确认服务管理器返回的状态，请刷新核对"
        reply = {"error": message}
    except (OSError, ValueError, KeyError, TypeError):
        reply = {"error": "读取或保存失败，请检查配置目录和磁盘空间，再刷新核对"}
    print(json.dumps(reply, ensure_ascii=True))


if __name__ == "__main__":
    main()
