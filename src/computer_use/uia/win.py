"""Windows UI Automation：快照、调用与读取。

为什么需要这条通道：``SendInput`` / ``keybd_event`` 在服务化会话或被隔离的
代理桌面里会被系统直接拒绝（``ERROR_ACCESS_DENIED``，事件计数为 0），而
UIA 的 ``InvokePattern`` 是跨进程 IPC，不经过输入队列，也不要求窗口在前台。
计算器这类 UWP 应用的按钮正好暴露了 ``InvokePattern``。

为什么用 Windows PowerShell 5.1 而不是 Python COM：UIAutomation 的 COM
接口没有可 ``Dispatch`` 的 CoClass 字符串（pywin32 会报「无效的类字符串」），
直接手写 vtable 又要维护一整套接口定义。PowerShell 自带 .NET 的
``System.Windows.Automation`` 封装，系统自带、零新增依赖，且 ``-STA`` 是
UIA 客户端的要求。

### 跨桌面前置（关键）

代理进程通常不在用户的交互桌面上（例如沙箱给每次执行新建一张 ``exebox-*``
桌面），而目标应用在 ``Default``。此时 ``AutomationElement.FromHandle`` 会直接抛
``Unrecognized error``——不是句柄错，是**当前线程没有那张桌面的访问权**。

所以在 ``FromHandle`` 之前必须先 ``OpenDesktop`` 拿到目标桌面的句柄，并**调用**一次
``SetThreadDesktop``。

注意 ``SetThreadDesktop`` 在已有窗口或钩子的进程里会返回 ``ERROR_BUSY (170)``，
线程桌面名也不会变；但**正是这一次调用**让后续的 UIA 代理能在这张桌面上完成
初始化——实测「只 OpenDesktop」稳定失败、「OpenDesktop + SetThreadDesktop」稳定成功。
因此这里忽略它的返回值，只保证调用发生。

所有定位优先用 ``AutomationId``（稳定的程序标识），找不到才回退到 ``Name``
（本地化文本，例如中文系统上的“八”“加”，跨语言会失效）。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from typing import Any

from .. import platform as plat
from ..types import ComputerUseError, ErrorCode

#: 一次 UIA 调用的默认超时。PowerShell 冷启动约 200~400ms，
#: 大窗口的全量快照可能到秒级；20s 足够覆盖两者，又不会在窗口卡死时挂住。
DEFAULT_TIMEOUT = 20.0

_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

$AE = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]

# 目标桌面名由 Python 侧决定：默认 Default（用户交互桌面）。
# 不写死在脚本里，是因为多用户 / 远程会话的交互桌面名未必叫 Default。
$desktopName = $env:CU_UIA_DESKTOP
if ([string]::IsNullOrEmpty($desktopName)) { $desktopName = 'Default' }

# 跨桌面访问的前置条件：当前线程必须对目标桌面持有句柄。
# 没有它，下游 FromHandle 会对一张不存在于本线程的桌面抛 "Unrecognized error"，
# 消息完全指向错误的方向（看起来像句柄失效）。
$sig = @'
using System;
using System.Runtime.InteropServices;
public class CuDesktop {
  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  public static extern IntPtr OpenDesktop(string name, uint flags, bool inherit, uint access);
  [DllImport("user32.dll", SetLastError=true)]
  public static extern bool SetThreadDesktop(IntPtr h);
  [DllImport("user32.dll", SetLastError=true)]
  public static extern bool CloseDesktop(IntPtr h);
}
'@
try { Add-Type -TypeDefinition $sig } catch { }

$desktop = [IntPtr]::Zero
$desktopError = 0
$threadSwitched = $false
try {
  # 0x017F = READOBJECTS|CREATEWINDOW|CREATEMENU|HOOKCONTROL|JOURNAL*|ENUMERATE|WRITEOBJECTS|SWITCHDESKTOP
  $desktop = [CuDesktop]::OpenDesktop($desktopName, 0, $false, 0x017F)
  if ($desktop -eq [IntPtr]::Zero) {
    $desktopError = [Runtime.InteropServices.Marshal]::GetLastWin32Error()
  } else {
    # 返回值可能是 False 且 GetLastError=170（ERROR_BUSY），但这次调用是 UIA 代理
    # 能在目标桌面上初始化的必要条件，所以不检查结果。
    $threadSwitched = [CuDesktop]::SetThreadDesktop($desktop)
  }
} catch { }

try {
  $root = $AE::FromHandle([IntPtr][long]$env:CU_UIA_WINDOW)
} catch {
  $root = $null
}

if ($null -eq $root) {
  # 区分「桌面拿不到」与「窗口真的不存在」：两者对调用方的处置完全不同。
  # 前者是环境/权限问题，后者是窗口关了。混成一个错误码会让排查方向全错。
  if ($desktop -eq [IntPtr]::Zero) {
    [ordered]@{ ok = $false; error = 'DESKTOP_UNAVAILABLE'; desktop = $desktopName; code = $desktopError } | ConvertTo-Json -Compress
  } else {
    [ordered]@{ ok = $false; error = 'WINDOW_NOT_FOUND' } | ConvertTo-Json -Compress
  }
  if ($desktop -ne [IntPtr]::Zero -and -not $threadSwitched) { [void][CuDesktop]::CloseDesktop($desktop) }
  exit 0
}

function Find-Target([string]$id) {
  $cond = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $id)
  $el = $root.FindFirst($TS::Descendants, $cond)
  if ($null -ne $el) { return $el }
  $cond = New-Object System.Windows.Automation.PropertyCondition($AE::NameProperty, $id)
  return $root.FindFirst($TS::Descendants, $cond)
}

try {
  # 旧的动作名 invoke 保留为 press 的别名：早期调用方与脚本都在用它，
  # 改语义而不留别名等于让它们静默走到 default 分支。
  $act = $env:CU_UIA_ACTION
  if ($act -eq 'invoke') { $act = 'press' }
  switch ($act) {
    'snapshot' {
      # 递归走 ControlViewWalker 而不是 FindAll：扁平列表丢了父子关系，
      # 上层只能把整棵树摆成一层，模型看不出「这个按钮属于哪个分组」。
      # 顺带把 depth 带出去，Python 侧一次遍历就能还原层级。
      $items = New-Object System.Collections.ArrayList
      function Walk-Node($el, [int]$depth) {
        if ($items.Count -ge 4000) { return }
        try {
          $c = $el.Current
          $r = $c.BoundingRectangle
          $bounds = $null
          if (-not $r.IsEmpty) {
            $bounds = [ordered]@{ x = $r.X; y = $r.Y; width = $r.Width; height = $r.Height }
          }
          [void]$items.Add([ordered]@{
            depth = $depth
            automation_id = $c.AutomationId
            name = $c.Name
            control_type = $c.ControlType.ProgrammaticName
            class_name = $c.ClassName
            enabled = $c.IsEnabled
            offscreen = $c.IsOffscreen
            bounds = $bounds
          })
          $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
          $child = $walker.GetFirstChild($el)
          while ($null -ne $child) {
            Walk-Node $child ($depth + 1)
            $child = $walker.GetNextSibling($child)
          }
        } catch {
          # 单个节点在遍历中被销毁是常态（列表滚动、页面刷新），
          # 它不该让整次快照失败：丢掉这一支就够。
        }
      }
      Walk-Node $root 0
      [ordered]@{
        ok = $true
        root = [ordered]@{ name = $root.Current.Name; class_name = $root.Current.ClassName }
        count = $items.Count
        truncated = ($items.Count -ge 4000)
        elements = @($items)
      } | ConvertTo-Json -Depth 6 -Compress
    }
    'press' {
      # 一个元素能用哪种「点击」模式取决于控件类型：按钮是 Invoke，
      # 复选框是 Toggle，列表/标签项是 SelectionItem。只试 Invoke 会把
      # 勾选框判成「不支持该模式」，调用方据此以为元素根本不可点击。
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      $done = $false
      $used = ''
      foreach ($p in @(
          [System.Windows.Automation.InvokePattern]::Pattern,
          [System.Windows.Automation.TogglePattern]::Pattern,
          [System.Windows.Automation.SelectionItemPattern]::Pattern)) {
        try {
          $pat = $el.GetCurrentPattern($p)
          if ($p.ProgrammaticName -eq 'TogglePatternIdentifiers.Pattern') { $pat.Toggle() }
          elseif ($p.ProgrammaticName -eq 'SelectionItemPatternIdentifiers.Pattern') { $pat.Select() }
          else { $pat.Invoke() }
          $used = $p.ProgrammaticName
          $done = $true
          break
        } catch { }
      }
      if (-not $done) {
        [ordered]@{ ok = $false; error = 'NOT_SUPPORTED'; message = '元素不暴露 Invoke / Toggle / SelectionItem 模式' } | ConvertTo-Json -Compress
        return
      }
      [ordered]@{
        ok = $true
        pattern = $used
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'set_value' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      $pat = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
      $pat.SetValue($env:CU_UIA_VALUE)
      [ordered]@{
        ok = $true
        pattern = 'ValuePatternIdentifiers.Pattern'
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'focus' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      # SetFocus 是纯 IPC：不移动光标、不改前台窗口，安静模式下也安全。
      $el.SetFocus()
      [ordered]@{
        ok = $true
        pattern = 'SetFocus'
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'increment' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      $pat = $el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
      $step = $pat.Current.SmallChange
      if ($step -le 0) { $step = 1 }
      $v = $pat.Current.Value + $step
      if ($v -gt $pat.Current.Maximum) { $v = $pat.Current.Maximum }
      $pat.SetValue($v)
      [ordered]@{ ok = $true; value = $v; automation_id = $el.Current.AutomationId; name = $el.Current.Name } | ConvertTo-Json -Compress
    }
    'decrement' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      $pat = $el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
      $step = $pat.Current.SmallChange
      if ($step -le 0) { $step = 1 }
      $v = $pat.Current.Value - $step
      if ($v -lt $pat.Current.Minimum) { $v = $pat.Current.Minimum }
      $pat.SetValue($v)
      [ordered]@{ ok = $true; value = $v; automation_id = $el.Current.AutomationId; name = $el.Current.Name } | ConvertTo-Json -Compress
    }
    'read' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        exit 0
      }
      $value = $null
      try {
        $pattern = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
        $value = $pattern.Current.Value
      } catch { }
      [ordered]@{
        ok = $true
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
        value = $value
        control_type = $el.Current.ControlType.ProgrammaticName
      } | ConvertTo-Json -Compress
    }
    default {
      [ordered]@{ ok = $false; error = 'BAD_ACTION'; message = $env:CU_UIA_ACTION } | ConvertTo-Json -Compress
    }
  }
} catch {
  $kind = 'EXCEPTION'
  if ($_.Exception -is [System.InvalidOperationException]) { $kind = 'NOT_SUPPORTED' }
  [ordered]@{ ok = $false; error = $kind; message = $_.Exception.Message } | ConvertTo-Json -Compress
} finally {
  # 句柄不关会随每次调用泄漏一个桌面句柄（进程生命周期内累积）。
  # 线程已切到该桌面时不能关（那会让线程的桌面句柄失效），交给进程退出回收。
  if ($desktop -ne [IntPtr]::Zero -and -not $threadSwitched) { [void][CuDesktop]::CloseDesktop($desktop) }
}
"""


def _powershell() -> str | None:
    """Windows PowerShell 5.1 的绝对路径；不存在返回 None。

    必须用 5.1（``WindowsPowerShell``），不能靠 PATH 里的 ``powershell``：
    某些环境把该名字指向 PowerShell 7，而 7 默认加载不到 ``UIAutomationClient``
    这套 .NET Framework 程序集。
    """
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    path = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return path if os.path.isfile(path) else None


def available() -> bool:
    """当前平台是否具备 UIA 通道。只探测，不启动进程、不抛异常。"""
    return plat.WINDOWS and _powershell() is not None


def _parse(stdout: str) -> dict[str, Any]:
    """从 PowerShell 输出里取出 JSON。

    DLL 加载警告、CLIXML 之类的噪声可能混在 stdout 前后，因此先整段解析，
    失败再按行倒序找第一个能解析的对象。
    """
    text = (stdout or "").strip()
    if not text:
        raise ComputerUseError(ErrorCode.INTERNAL, "UIA 没有返回任何内容", "重试；仍失败则检查窗口是否已关闭")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise ComputerUseError(
        ErrorCode.INTERNAL,
        "UIA 返回了无法解析的内容",
        f"原始输出前 300 字符：{text[:300]}",
    )


def _run(
    action: str,
    window_id: int,
    target: str | None = None,
    value: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    exe = _powershell()
    if exe is None:
        raise ComputerUseError(
            ErrorCode.PLATFORM_UNSUPPORTED,
            "找不到 Windows PowerShell 5.1，UIA 通道不可用",
            r"确认 %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe 存在",
        )

    env = os.environ.copy()
    env["CU_UIA_ACTION"] = action
    env["CU_UIA_WINDOW"] = str(int(window_id))
    if target is not None:
        env["CU_UIA_TARGET"] = target
    if value is not None:
        env["CU_UIA_VALUE"] = value

    encoded = base64.b64encode(_PS_SCRIPT.encode("utf-16-le")).decode("ascii")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        cp = subprocess.run(
            [
                exe,
                "-NoProfile",
                "-NonInteractive",
                "-STA",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired as e:
        raise ComputerUseError(
            ErrorCode.TIMEOUT,
            f"UIA {action} 超时（{timeout:g}s）",
            "窗口可能无响应；先用 list_windows 确认窗口状态",
        ) from e
    except OSError as e:
        raise ComputerUseError(ErrorCode.INTERNAL, f"无法启动 UIA 桥接进程：{e}", "检查 PowerShell 是否可执行") from e

    if cp.returncode != 0 and not cp.stdout.strip():
        detail = (cp.stderr or "").strip()[:300]
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"UIA 桥接进程退出码 {cp.returncode}",
            detail or "没有 stderr 输出",
        )

    data = _parse(cp.stdout)
    if data.get("ok"):
        return data

    error = str(data.get("error") or "INTERNAL")
    message = str(data.get("message") or "")
    if error == "DESKTOP_UNAVAILABLE":
        # 拿不到目标桌面访问权不是「窗口没了」：让调用方去查窗口是徒劳的，
        # 真实原因是代理进程被隔离在另一张桌面上。
        desktop = str(data.get("desktop") or "?")
        code = data.get("code")
        raise ComputerUseError(
            ErrorCode.PLATFORM_UNSUPPORTED,
            f"无法获取桌面 {desktop!r} 的访问权（Win32 错误码 {code}）",
            "确认代理进程与目标应用在同一会话；必要时用 CU_UIA_DESKTOP 指定桌面名",
        )
    if error == "WINDOW_NOT_FOUND":
        raise ComputerUseError(
            ErrorCode.WINDOW_NOT_FOUND,
            f"窗口 {window_id} 在 UIA 侧不存在",
            "调用 list_windows 重新枚举；窗口可能已关闭",
        )
    if error == "NOT_FOUND":
        target_text = str(data.get("target") or target or "")
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE,
            f"窗口 {window_id} 中找不到 UIA 元素 {target_text!r}",
            "先调用 snapshot 查看 automation_id；Name 只作为本地化回退",
        )
    if error == "NOT_SUPPORTED":
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"元素不支持该 UIA 模式：{message or target}",
            "确认元素类型；快照里的 control_type 可作参考",
        )
    raise ComputerUseError(
        ErrorCode.INTERNAL,
        f"UIA {action} 失败：{error}",
        message or "未提供详细信息",
    )


def snapshot(
    window_id: int, timeout: float = DEFAULT_TIMEOUT
) -> tuple[list[dict[str, Any]], bool]:
    """返回窗口内全部 UIA 节点的扁平列表，以及是否因节点过多被截断。

    每个节点含 ``depth`` / ``automation_id`` / ``name`` / ``control_type`` /
    ``class_name`` / ``enabled`` / ``offscreen`` / ``bounds``。
    ``depth`` 是相对窗口根的层级，调用方据此还原父子关系（UIA 侧遍历是
    深度优先前序，同一层的节点连续出现）。
    ``bounds`` 是屏幕物理像素。
    """
    data = _run("snapshot", window_id, timeout=timeout)
    elements = data.get("elements") or []
    if isinstance(elements, dict):
        elements = [elements]
    return [dict(item) for item in elements], bool(data.get("truncated"))


def invoke(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """对元素触发语义动作（``press`` 的旧名，保留给已有调用方）。"""
    return _run("press", window_id, target=automation_id, timeout=timeout)


def press(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """按元素类型选择合适的点击模式：Invoke → Toggle → SelectionItem。

    只试 ``InvokePattern`` 会把复选框、列表项、标签页判成「不支持」——
    它们本身可以点，只是不由 Invoke 实现。
    """
    return _run("press", window_id, target=automation_id, timeout=timeout)


def set_value(
    window_id: int, automation_id: str, value: str, timeout: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """通过 ``ValuePattern`` 直接写值，相当于把文本塞进输入框而不按键。"""
    return _run("set_value", window_id, target=automation_id, value=value, timeout=timeout)


def focus(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """把一个元素设为键盘焦点。纯 IPC，不动光标也不改前台窗口。"""
    return _run("focus", window_id, target=automation_id, timeout=timeout)


def increment(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """把 ``RangeValuePattern`` 的值加一个 ``SmallChange``。"""
    return _run("increment", window_id, target=automation_id, timeout=timeout)


def decrement(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """把 ``RangeValuePattern`` 的值减一个 ``SmallChange``。"""
    return _run("decrement", window_id, target=automation_id, timeout=timeout)


def read(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """读取元素的 ``Name`` 与可选的 ``ValuePattern.Value``。

    UIA 没有通用的「文本」属性：计算器的结果放在 ``Name`` 里
    （形如“显示为 16”），编辑框放在 ``Value`` 里。两者都返回，由调用方取用。
    """
    return _run("read", window_id, target=automation_id, timeout=timeout)


def wait_text(
    window_id: int,
    automation_id: str,
    contains: str | None = None,
    timeout: float = 5.0,
    interval: float = 0.1,
) -> dict[str, Any]:
    """轮询读取，直到 ``name`` 或 ``value`` 包含目标子串（None 表示任意非空）。

    计算器的结果更新是异步的：``Invoke`` 返回时窗口可能还没重绘完。
    固定 sleep 要么不够、要么白等，直接轮询读取更稳。
    """
    import time

    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while True:
        last = read(window_id, automation_id)
        haystack = f"{last.get('name') or ''}\n{last.get('value') or ''}"
        if (contains is None and haystack.strip()) or (contains is not None and contains in haystack):
            return last
        if time.monotonic() >= deadline:
            raise ComputerUseError(
                ErrorCode.TIMEOUT,
                f"等待 UIA 文本超时：{automation_id} 未出现 {contains!r}",
                f"最后一次读到：{last.get('name')!r} / {last.get('value')!r}",
            )
        time.sleep(interval)
