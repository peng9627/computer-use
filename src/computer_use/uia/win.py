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
# 显式指定与默认值必须区别对待：显式指定而拿不到句柄时，继续在「别的桌面」
# 上执行会把「桌面选错」静默变成「随手在当前桌面干活」，结果看着像成功。
$desktopName = $env:CU_UIA_DESKTOP
$desktopExplicit = -not [string]::IsNullOrEmpty($desktopName)
if (-not $desktopExplicit) { $desktopName = 'Default' }

# 快照预算：节点数与单字段文本长度。默认值写在这里而不是 Python 侧，
# 是因为遍历发生在本进程内，中途改不了上限；Python 只能把预算提前传进来。
$maxNodes = 4000
if (-not [string]::IsNullOrEmpty($env:CU_UIA_MAX_NODES)) { $maxNodes = [int]$env:CU_UIA_MAX_NODES }
if ($maxNodes -le 0) { $maxNodes = 4000 }
$textLimit = 1000
if (-not [string]::IsNullOrEmpty($env:CU_UIA_TEXT_LIMIT)) { $textLimit = [int]$env:CU_UIA_TEXT_LIMIT }

# 跨桌面访问的前置条件：当前线程必须对目标桌面持有句柄。
# 没有它，下游 FromHandle 会对一张不存在于本线程的桌面抛 "Unrecognized error"，
# 消息完全指向错误的方向（看起来像句柄失效）。
$sig = @'
using System;
using System.Text;
using System.Collections.Generic;
using System.Runtime.InteropServices;

public class CuDesktop {
  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  public static extern IntPtr OpenDesktop(string name, uint flags, bool inherit, uint access);
  [DllImport("user32.dll", SetLastError=true)]
  public static extern bool SetThreadDesktop(IntPtr h);
  [DllImport("user32.dll", SetLastError=true)]
  public static extern bool CloseDesktop(IntPtr h);
  [DllImport("kernel32.dll")]
  public static extern uint GetCurrentThreadId();
  [DllImport("user32.dll", SetLastError=true)]
  public static extern IntPtr GetThreadDesktop(uint id);
  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  public static extern bool GetUserObjectInformation(IntPtr h, int i, StringBuilder b, uint n, out uint need);
  [DllImport("user32.dll", SetLastError=true)]
  public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll", SetLastError=true)]
  public static extern bool IsWindow(IntPtr h);

  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  static extern IntPtr OpenWindowStation(string name, bool inherit, uint access);
  [DllImport("user32.dll", SetLastError=true)]
  static extern bool CloseWindowStation(IntPtr h);
  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  static extern bool EnumDesktops(IntPtr hwinsta, EnumDesktopProc cb, IntPtr p);
  [DllImport("user32.dll", SetLastError=true)]
  static extern bool EnumDesktopWindows(IntPtr hdesk, EnumWindowsProc cb, IntPtr p);
  delegate bool EnumDesktopProc(IntPtr name, IntPtr p);
  delegate bool EnumWindowsProc(IntPtr hwnd, IntPtr p);

  /// 当前线程所在桌面名。拿不到返回空串。
  public static string ThreadDesktopName() {
    IntPtr h = GetThreadDesktop(GetCurrentThreadId());
    if (h == IntPtr.Zero) return "";
    var sb = new StringBuilder(260);
    uint need;
    if (!GetUserObjectInformation(h, 2, sb, 520, out need)) return "";
    return sb.ToString();
  }

  /// 本窗口站（WinSta0）下的全部桌面名。
  public static string[] DesktopNames() {
    var list = new List<string>();
    IntPtr ws = OpenWindowStation("WinSta0", false, 0x0001 | 0x0100 | 0x0002);
    if (ws == IntPtr.Zero) return list.ToArray();
    try {
      EnumDesktopProc cb = delegate(IntPtr name, IntPtr p) {
        string s = Marshal.PtrToStringUni(name);
        if (!string.IsNullOrEmpty(s)) list.Add(s);
        return true;
      };
      EnumDesktops(ws, cb, IntPtr.Zero);
      GC.KeepAlive(cb);
    } finally { CloseWindowStation(ws); }
    return list.ToArray();
  }

  /// 这个窗口落在哪张桌面。找不到返回空串。
  /// 为什么需要它：FromHandle 在别的桌面上只会抛 "Unrecognized error"，
  /// 与「窗口已关闭」的表现完全一致；不反查桌面名就只能瞎猜。
  public static string FindWindowDesktop(long target) {
    IntPtr t = new IntPtr(target);
    foreach (string n in DesktopNames()) {
      IntPtr h = OpenDesktop(n, 0, false, 0x0001 | 0x0040);
      if (h == IntPtr.Zero) continue;
      try {
        bool hit = false;
        EnumWindowsProc cb = delegate(IntPtr w, IntPtr p) {
          if (w == t) { hit = true; return false; }
          return true;
        };
        EnumDesktopWindows(h, cb, IntPtr.Zero);
        GC.KeepAlive(cb);
        if (hit) return n;
      } finally { CloseDesktop(h); }
    }
    return "";
  }
}
'@
try { Add-Type -TypeDefinition $sig } catch { }

$desktop = [IntPtr]::Zero
$desktopError = 0
$threadSwitched = $false
$threadDesktop = ''
try { $threadDesktop = [CuDesktop]::ThreadDesktopName() } catch { }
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

$window = [IntPtr][long]$env:CU_UIA_WINDOW
$root = $null
try {
  $root = $AE::FromHandle($window)
} catch {
  $root = $null
}

if ($null -eq $root) {
  # 三种失败原因对调用方的处置完全不同，必须分开报：
  #   DESKTOP_UNAVAILABLE —— 指定（或默认）的桌面根本打不开：环境/权限问题。
  #   DESKTOP_MISMATCH    —— 桌面打得开，但窗口不在这张桌面上：桌面名选错了。
  #   WINDOW_NOT_FOUND    —— 窗口确实不存在（已关闭 / 句柄早就失效）。
  # 混成一个码会让排查方向全错：用户会去查 list_windows，而真正要改的
  # 是 CU_UIA_DESKTOP，或者干脆重开目标程序。
  #
  # 先反查窗口真实落在哪张桌面：这是唯一能把「桌面选错」与「窗口没了」
  # 分开的证据。反查为空表明确实不存在，此时才报 WINDOW_NOT_FOUND。
  #
  # 变量名不能叫 $home：PowerShell 里 $HOME 是只读自动变量（大小写不敏感），
  # 赋值会抛 VariableNotWritable，配合 $ErrorActionPreference='Stop' 直接把整个
  # 脚本打断，stdout 空掉、退出码 1，上层只能报成 INTERNAL——本来要修的静默
  # 误报，换个名字就变成了另一种误报。
  $windowDesktop = ''
  try { $windowDesktop = [CuDesktop]::FindWindowDesktop($window.ToInt64()) } catch { }
  if ($desktop -eq [IntPtr]::Zero) {
    [ordered]@{
      ok = $false
      error = 'DESKTOP_UNAVAILABLE'
      desktop = $desktopName
      code = $desktopError
      home_desktop = $windowDesktop
    } | ConvertTo-Json -Compress
  } elseif (-not [string]::IsNullOrEmpty($windowDesktop) -and $windowDesktop -ne $desktopName) {
    [ordered]@{
      ok = $false
      error = 'DESKTOP_MISMATCH'
      desktop = $desktopName
      actual_desktop = $windowDesktop
      window_desktop = $windowDesktop
      thread_desktop = $threadDesktop
    } | ConvertTo-Json -Compress
  } else {
    [ordered]@{ ok = $false; error = 'WINDOW_NOT_FOUND'; home_desktop = $windowDesktop } | ConvertTo-Json -Compress
  }
  if ($desktop -ne [IntPtr]::Zero -and -not $threadSwitched) { [void][CuDesktop]::CloseDesktop($desktop) }
  exit 0
}

if ($desktopExplicit -and $desktop -eq [IntPtr]::Zero) {
  # FromHandle 成功不代表桌面选对了：它只要求窗口对**当前线程**可见。窗口恰好
  # 就在代理自己的桌面上时，FromHandle 照样拿得到树，于是「桌面名写错」被静默
  # 变成「在当前桌面正常干活」，调用方以为自己的配置生效了。
  # 显式指定桌面却打不开时到此为止，否则这一步的语义就是假的。
  $windowDesktop = ''
  try { $windowDesktop = [CuDesktop]::FindWindowDesktop($window.ToInt64()) } catch { }
  [ordered]@{
    ok = $false
    error = 'DESKTOP_UNAVAILABLE'
    desktop = $desktopName
    code = $desktopError
    home_desktop = $windowDesktop
  } | ConvertTo-Json -Compress
  exit 0
}

# 拿到树不代表桌面选对了。FromHandle 只要求窗口对**当前线程**可见：
# SetThreadDesktop 在已有窗口/钩子的进程里会返回 ERROR_BUSY（170），线程仍留在
# 原桌面；此时若窗口恰好也在原桌面，FromHandle 照样成功，于是「CU_UIA_DESKTOP
# 写了一个根本拿不到的桌面」被静默变成「在当前桌面正常干活」—调用方以为配置
# 生效了。仅在「显式指定 + 切不过去 + 指定的不是本线程桌面」时才多花一次反查。
if ($desktopExplicit -and -not $threadSwitched -and $desktopName -ne $threadDesktop) {
  $actual = ''
  try { $actual = [CuDesktop]::FindWindowDesktop($window.ToInt64()) } catch { }
  if (-not [string]::IsNullOrEmpty($actual) -and $actual -ne $desktopName) {
    [ordered]@{
      ok = $false
      error = 'DESKTOP_MISMATCH'
      desktop = $desktopName
      actual_desktop = $actual
      window_desktop = $actual
      thread_desktop = $threadDesktop
      reason = 'thread_desktop_not_switched'
    } | ConvertTo-Json -Compress
    exit 0
  }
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
        if ($items.Count -ge $maxNodes) { return }
        try {
          $c = $el.Current
          $r = $c.BoundingRectangle
          $bounds = $null
          if (-not $r.IsEmpty) {
            $bounds = [ordered]@{ x = $r.X; y = $r.Y; width = $r.Width; height = $r.Height }
          }
          $ctype = $c.ControlType.ProgrammaticName
          $item = [ordered]@{
            depth = $depth
            automation_id = $c.AutomationId
            name = $c.Name
            control_type = $ctype
            class_name = $c.ClassName
            enabled = $c.IsEnabled
            offscreen = $c.IsOffscreen
            is_password = $c.IsPassword
            bounds = $bounds
          }
          # 只给「可能含用户文本」的控件读值，且密码控件一律不读。
          # 为什么不在 Python 侧按需读：UIA 每读一次值都是一次跨进程 IPC，
          # 逐个补读会让一次取树变成上百次往返；而这里的遍历本来就在
          # 同一个桥接进程里，顺手取最便宜。
          # 密码控件不读的理由不是「没必要」而是「读出来就不该存在」：
          # 一旦进了 JSON、进了日志、进了模型上下文，就收不回来了。
          if (-not $c.IsPassword -and $ctype -in @('ControlType.Edit','ControlType.Document','ControlType.ComboBox')) {
            try {
              $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
              $text = [string]$vp.Current.Value
              if ($textLimit -gt 0 -and $text.Length -gt $textLimit) {
                # 长文本（整个文档 / 满屏日志）会把树的体积放大几个数量级，
                # 而模型只需要知道「里面有什么」。截断必须带标记，不能静默切。
                $text = $text.Substring(0, $textLimit) + "……(truncated, " + $text.Length + " chars)"
              }
              $item['value'] = $text
              $item['value_readable'] = $true
            } catch {
              # 没有 ValuePattern 的编辑控件（自绘输入框）是常态，不是错误
            }
          }
          # 滑块 / 数值调节器 / 进度条把「当前值」放在 RangeValuePattern 里，
          # 没有 ValuePattern。只读 Edit/Document/ComboBox 会让这类控件的 value
          # 恒为 None：调用方分不清「是 0」还是「读不到」，也就无法验证
          # increment / decrement 到底动没动。读数与写值走同一个 Pattern 的属性，
          # 代价同一次 IPC，顺手取。
          if (-not $c.IsPassword -and $ctype -in @('ControlType.Slider','ControlType.Spinner',
                                                   'ControlType.ProgressBar')) {
            try {
              $rv = $el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
              $item['value'] = $rv.Current.Value
              $item['value_readable'] = $true
              # 步长与上下界带出去：上层据此判断「再按一次会不会越界」，
              # 不必为了算边界再起一次桥接。
              $item['range'] = [ordered]@{
                minimum = $rv.Current.Minimum
                maximum = $rv.Current.Maximum
                small_change = $rv.Current.SmallChange
                large_change = $rv.Current.LargeChange
              }
            } catch { }
          }
          # 支持的语义动作必须**探**出来而不是按控件类型猜：猜错的代价是模型
          # 按树里的承诺发 press，结果是 ACTION_UNSUPPORTED 加一次失败的降级。
          # 四个 Pattern 各试一次 GetCurrentPattern，失败的控件会抛异常，代价
          # 与读一次属性同级；只在可交互类控件上做，静态文本跳过。
          $acts = New-Object System.Collections.ArrayList
          if ($ctype -in @('ControlType.Button','ControlType.CheckBox','ControlType.RadioButton',
                           'ControlType.MenuItem','ControlType.Hyperlink','ControlType.TabItem',
                           'ControlType.SplitButton','ControlType.ListItem')) {
            try { [void]$el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern); [void]$acts.Add('press') } catch { }
            try { [void]$el.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern); if (-not $acts.Contains('press')) { [void]$acts.Add('press') } } catch { }
            try { [void]$el.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern); if (-not $acts.Contains('press')) { [void]$acts.Add('press') } } catch { }
          }
          if ($ctype -in @('ControlType.Edit','ControlType.Document','ControlType.ComboBox')) {
            try {
              $vp0 = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
              # 只读控件照样报 set_value：调用方能拿到明确的「不可写」错误，
              # 比树里干脆不提这个动作更好诊断。
              if (-not $c.IsPassword) { [void]$acts.Add('set_value') }
            } catch { }
          }
          if ($ctype -eq 'ControlType.Slider' -or $ctype -eq 'ControlType.Spinner') {
            try {
              [void]$el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
              [void]$acts.Add('increment'); [void]$acts.Add('decrement')
            } catch { }
          }
          # 滚动能力必须判 Scrollable 而不能只判 Pattern 存在：静态容器（外层面板、
          # 固定布局的 Pane）同样暴露 ScrollPattern，但自报不可滚。只判存在会让树里
          # 挂满 scroll，模型照着发过去只会拿到 NOT_SCROLLABLE——比不提更糟。
          try {
            $sp = $el.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
            if ($sp.Current.VerticallyScrollable -or $sp.Current.HorizontallyScrollable) {
              [void]$acts.Add('scroll')
            }
          } catch { }
          if ($acts.Count -gt 0) { $item['actions'] = @($acts) }
          [void]$items.Add($item)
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
      # 原因先算好再放进哈希表：`key = if (...) {...}` 在 PowerShell 5.1 的
      # 哈希表字面量里解析行为不统一，显式变量最安全。
      $isTruncated = ($items.Count -ge $maxNodes)
      $truncReason = $null
      if ($isTruncated) { $truncReason = "max_nodes=$maxNodes 已满" }
      [ordered]@{
        ok = $true
        root = [ordered]@{ name = $root.Current.Name; class_name = $root.Current.ClassName }
        count = $items.Count
        truncated = $isTruncated
        truncated_reason = $truncReason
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
      if ($el.Current.IsPassword) {
        # 密码框不赋值：ValuePattern.SetValue 会把明文塞进一个我们承诺不读的控件里，
        # 而它读不回来（IsPassword 的 Value 恒为空），无法验证也无法追查。
        # 登录场景应改用 type_text，走真实键盘输入。
        [ordered]@{ ok = $false; error = 'PASSWORD_FIELD'; message = '元素是密码框，拒绝写入；改用 type_text' } | ConvertTo-Json -Compress
        return
      }
      $pat = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
      if ($pat.Current.IsReadOnly) {
        # 只读控件调 SetValue 会抛 InvalidOperationException("Value is read-only.")，
        # 而 PowerShell 会把它包成 MethodInvocationException，桥接的 catch 只能看到
        # 包装层、归成 EXCEPTION，上层再报成 INTERNAL——「控件只读」是可预期事实，
        # 不该表现为内部错误。这里前置判掉，并带上当前值供调用方确认。
        $cur = $null
        try { $cur = [string]$pat.Current.Value } catch { }
        [ordered]@{
          ok = $false
          error = 'VALUE_NOT_APPLIED'
          applied = $false
          value = $cur
          expected = $env:CU_UIA_VALUE
          reason = 'read_only'
          pattern = 'ValuePatternIdentifiers.Pattern'
          automation_id = $el.Current.AutomationId
          name = $el.Current.Name
        } | ConvertTo-Json -Compress
        return
      }
      $pat.SetValue($env:CU_UIA_VALUE)
      # 写完必须回读：控件忽略写入（只读、校验器拒绝、自定义控件不吃 SetValue）
      # 时 SetValue 不会抛异常，不回读就等于把「没写进去」报成成功。
      # 只重读、不重写：重写会把一次确定失败变成两次未定义行为。
      $after = $null
      try { $after = [string]$pat.Current.Value } catch { }
      $applied = ($null -ne $after -and $after -ceq [string]$env:CU_UIA_VALUE)
      [ordered]@{
        ok = $applied
        error = $(if ($applied) { $null } else { 'VALUE_NOT_APPLIED' })
        applied = $applied
        value = $after
        expected = $env:CU_UIA_VALUE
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
      if ($pat.Current.IsReadOnly) {
        # 同 set_value：只读的 RangeValue 调 SetValue 会抛 InvalidOperationException，
        # 被包成 MethodInvocationException 后归成内部错误。只读是可预期事实。
        $cur = $null
        try { $cur = $pat.Current.Value } catch { }
        [ordered]@{
          ok = $false
          error = 'RANGE_NOT_APPLIED'
          applied = $false
          value = $cur
          reason = 'read_only'
          automation_id = $el.Current.AutomationId
          name = $el.Current.Name
        } | ConvertTo-Json -Compress
        return
      }
      $step = $pat.Current.SmallChange
      # SmallChange 在不支持微调的控件上返回 double.NaN，而 PowerShell 里
      # ``NaN -le 0`` 是 False——只写 ``-le 0`` 会把 NaN 原样带进下面的加法，
      # 结果 $v 也是 NaN，SetValue(NaN) 要么被应用忽略、要么把值写成乱数据，
      # 而这里照样报 ok=true。必须显式拦 NaN。
      if ([double]::IsNaN($step) -or $step -le 0) { $step = 1 }
      $before = $pat.Current.Value
      $max = $pat.Current.Maximum
      $v = $before + $step
      if ($v -gt $max) { $v = $max }
      if ($v -eq $before) {
        # 已经在最大值：SetValue 不会抛异常，也不会有任何变化。不回判就会
        # 把「一动不动」报成步进成功，调用方据此以为值变了。
        [ordered]@{
          ok = $false
          error = 'RANGE_AT_EDGE'
          edge = 'max'
          value = $before
          maximum = $max
          step = $step
          automation_id = $el.Current.AutomationId
          name = $el.Current.Name
        } | ConvertTo-Json -Compress
        return
      }
      $pat.SetValue($v)
      # 与 set_value 同理：控件可能忽略写入（只读 RangeValue、自定义控件）。
      # 只重读、不重写——重写会把一次确定失败变成两次未定义行为。
      $after = $null
      try { $after = $pat.Current.Value } catch { }
      $applied = ($null -ne $after -and [math]::Abs([double]$after - $v) -lt 1e-9)
      [ordered]@{
        ok = $applied
        error = $(if ($applied) { $null } else { 'RANGE_NOT_APPLIED' })
        applied = $applied
        before = $before
        value = $after
        expected = $v
        step = $step
        minimum = $pat.Current.Minimum
        maximum = $max
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'decrement' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        return
      }
      $pat = $el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
      if ($pat.Current.IsReadOnly) {
        # 同 increment：只读 RangeValue 的 SetValue 会抛，包成包装异常后变内部错误。
        $cur = $null
        try { $cur = $pat.Current.Value } catch { }
        [ordered]@{
          ok = $false
          error = 'RANGE_NOT_APPLIED'
          applied = $false
          value = $cur
          reason = 'read_only'
          automation_id = $el.Current.AutomationId
          name = $el.Current.Name
        } | ConvertTo-Json -Compress
        return
      }
      $step = $pat.Current.SmallChange
      # 同 increment：NaN 必须显式拦，``NaN -le 0`` 为 False。
      if ([double]::IsNaN($step) -or $step -le 0) { $step = 1 }
      $before = $pat.Current.Value
      $min = $pat.Current.Minimum
      $v = $before - $step
      if ($v -lt $min) { $v = $min }
      if ($v -eq $before) {
        [ordered]@{
          ok = $false
          error = 'RANGE_AT_EDGE'
          edge = 'min'
          value = $before
          minimum = $min
          step = $step
          automation_id = $el.Current.AutomationId
          name = $el.Current.Name
        } | ConvertTo-Json -Compress
        return
      }
      $pat.SetValue($v)
      $after = $null
      try { $after = $pat.Current.Value } catch { }
      $applied = ($null -ne $after -and [math]::Abs([double]$after - $v) -lt 1e-9)
      [ordered]@{
        ok = $applied
        error = $(if ($applied) { $null } else { 'RANGE_NOT_APPLIED' })
        applied = $applied
        before = $before
        value = $after
        expected = $v
        step = $step
        minimum = $min
        maximum = $pat.Current.Maximum
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'scroll' {
      # ScrollPattern 是跨进程 IPC：不动光标、不改前台、不往输入队列投事件。
      # 这正是它存在的意义——坐标通道的滚轮注入必须让目标窗口在前台，
      # 而「只读地往下看一屏」不该把用户的窗口抢过来。
      $id = $env:CU_UIA_TARGET
      if ([string]::IsNullOrEmpty($id)) {
        # 没有定位键时滚窗口根：调用方可能只想「把这个窗口往下翻」，
        # 而窗口根自己往往没有 AutomationId。
        $el = $root
      } else {
        $el = Find-Target $id
        if ($null -eq $el) {
          [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $id } | ConvertTo-Json -Compress
          return
        }
      }
      $dy = 0
      $dx = 0
      $raw = $env:CU_UIA_SCROLL
      if (-not [string]::IsNullOrEmpty($raw)) {
        $pair = $raw.Split(',')
        if ($pair.Length -ge 2) { $dy = [int]$pair[0]; $dx = [int]$pair[1] }
      }
      try {
        $pat = $el.GetCurrentPattern([System.Windows.Automation.ScrollPattern]::Pattern)
      } catch {
        # 「有这个控件但没有这个 Pattern」与「Pattern 有但不可滚」是两种情形，
        # 但调用方的处置相同（换目标或换通道），所以合成一个错误码。
        [ordered]@{
          ok = $false
          error = 'NOT_SCROLLABLE'
          message = '元素不暴露 ScrollPattern'
          automation_id = $el.Current.AutomationId
          control_type = $el.Current.ControlType.ProgrammaticName
        } | ConvertTo-Json -Compress
        return
      }
      $vCan = $false
      $hCan = $false
      $beforeV = -1
      $beforeH = -1
      try {
        $cur = $pat.Current
        $vCan = $cur.VerticallyScrollable
        $hCan = $cur.HorizontallyScrollable
        $beforeV = [double]$cur.VerticalScrollPercent
        $beforeH = [double]$cur.HorizontalScrollPercent
      } catch { }
      if (-not $vCan -and -not $hCan) {
        # 必须判 Scrollable 而不能只判 Pattern 存在：静态容器同样暴露 ScrollPattern，
        # 对它发 Scroll 会抛 InvalidOperationException，把「这里根本不能滚」报成内部错误。
        [ordered]@{
          ok = $false
          error = 'NOT_SCROLLABLE'
          message = '控件自报不可滚动'
          automation_id = $el.Current.AutomationId
          control_type = $el.Current.ControlType.ProgrammaticName
        } | ConvertTo-Json -Compress
        return
      }
      # 只对「请求了且真的可滚」的轴发指令：对不可滚的轴传 NoAmount，
      # 否则 Scroll() 会为那一个轴抛异常，把整次本可成功的滚动变成失败。
      $SA = [System.Windows.Automation.ScrollAmount]
      $hAmt = $SA::NoAmount
      $vAmt = $SA::NoAmount
      if ($dx -ne 0 -and $hCan) {
        # |n| >= 3 按「大增量」，否则按「小增量」：与坐标通道「1 格 = 一行」的
        # 直觉对齐，又不至于让 down:5 需要发五次 IPC。
        if ([math]::Abs($dx) -ge 3) {
          $hAmt = if ($dx -gt 0) { $SA::LargeIncrement } else { $SA::LargeDecrement }
        } else {
          $hAmt = if ($dx -gt 0) { $SA::SmallIncrement } else { $SA::SmallDecrement }
        }
      }
      if ($dy -ne 0 -and $vCan) {
        if ([math]::Abs($dy) -ge 3) {
          $vAmt = if ($dy -gt 0) { $SA::LargeIncrement } else { $SA::LargeDecrement }
        } else {
          $vAmt = if ($dy -gt 0) { $SA::SmallIncrement } else { $SA::SmallDecrement }
        }
      }
      if ($hAmt -eq $SA::NoAmount -and $vAmt -eq $SA::NoAmount) {
        [ordered]@{
          ok = $false
          error = 'NOT_SCROLLABLE'
          message = '请求的方向在该控件上不可滚动'
          vertically_scrollable = $vCan
          horizontally_scrollable = $hCan
          dy = $dy
          dx = $dx
          automation_id = $el.Current.AutomationId
          control_type = $el.Current.ControlType.ProgrammaticName
        } | ConvertTo-Json -Compress
        return
      }
      $pat.Scroll($hAmt, $vAmt)
      # 回读验证：Scroll() 不会因为「已经到底」而抛异常，只是什么都不做。
      # 不回读就等于把「一动不动」报成滚动成功，调用方据此以为翻页了。
      $afterV = -1
      $afterH = -1
      try {
        $after = $pat.Current
        $afterV = [double]$after.VerticalScrollPercent
        $afterH = [double]$after.HorizontalScrollPercent
      } catch { }
      $movedV = ($vAmt -ne $SA::NoAmount -and $afterV -ne $beforeV)
      $movedH = ($hAmt -ne $SA::NoAmount -and $afterH -ne $beforeH)
      $moved = ($movedV -or $movedH)
      # 进度百分比读不到（自绘列表常报 -1）时无法回读验证。这时**不能**声称滚成功，
      # 也不能罐报失败：前者是数据造假，后者会诱发一次重复滚动。
      $known = ($beforeV -ge 0 -or $beforeH -ge 0)
      $atEdge = $false
      if (-not $moved) {
        if ($vAmt -ne $SA::NoAmount) {
          if ($dy -gt 0 -and $beforeV -ge 100) { $atEdge = $true }
          if ($dy -lt 0 -and $beforeV -le 0) { $atEdge = $true }
        }
        if ($hAmt -ne $SA::NoAmount) {
          if ($dx -gt 0 -and $beforeH -ge 100) { $atEdge = $true }
          if ($dx -lt 0 -and $beforeH -le 0) { $atEdge = $true }
        }
      }
      $err = $null
      if (-not $moved) {
        # 边界与「滚了但没动」都归为失败，但用 at_edge 区分：
        # 前者是「内容就这么多」，后者可能是自绘控件不吃 ScrollPattern 的增量。
        if (-not $known) { $err = 'UNVERIFIED' }
        elseif ($atEdge) { $err = 'AT_EDGE' }
        else { $err = 'NOT_SCROLLED' }
      }
      [ordered]@{
        ok = $moved
        error = $err
        pattern = 'ScrollPatternIdentifiers.Pattern'
        moved = $moved
        at_edge = $atEdge
        percent_known = $known
        dy = $dy
        dx = $dx
        before_v = $beforeV
        after_v = $afterV
        before_h = $beforeH
        after_h = $afterH
        vertically_scrollable = $vCan
        horizontally_scrollable = $hCan
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
      } | ConvertTo-Json -Compress
    }
    'read' {
      $el = Find-Target $env:CU_UIA_TARGET
      if ($null -eq $el) {
        [ordered]@{ ok = $false; error = 'NOT_FOUND'; target = $env:CU_UIA_TARGET } | ConvertTo-Json -Compress
        exit 0
      }
      $value = $null
      $range = $null
      try {
        $pattern = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
        $value = $pattern.Current.Value
      } catch {
        # 只有 RangeValuePattern 的控件（滑块 / 数值调节器 / 进度条）
        # 用 ValuePattern 读必然失败，之前就退回 null，于是「值是 0」与
        # 「读不到」在输出上一模一样。increment / decrement 的验证正是靠
        # 这个值，读不到就等于无法验证。
        try {
          $rv = $el.GetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern)
          $value = $rv.Current.Value
          $range = [ordered]@{
            minimum = $rv.Current.Minimum
            maximum = $rv.Current.Maximum
            small_change = $rv.Current.SmallChange
            large_change = $rv.Current.LargeChange
          }
        } catch { }
      }
      $isPassword = $el.Current.IsPassword
      if ($isPassword) {
        # 同样不吐明文。「读不到」与「不该读」在输出上必须可区分，
        # 否则调用方会把空值当成「输入框是空的」。
        $value = $null
      }
      $out = [ordered]@{
        ok = $true
        automation_id = $el.Current.AutomationId
        name = $el.Current.Name
        value = $value
        is_password = $isPassword
        control_type = $el.Current.ControlType.ProgrammaticName
      }
      if ($null -ne $range) { $out['range'] = $range }
      $out | ConvertTo-Json -Compress -Depth 4
    }
    'focus_state' {
      # 键盘焦点校验。type_text 注入的是全局事件流，落点是「当前焦点控件」而不是
      # 调用方以为的那个元素：窗口在前台并不能证明焦点就在我们要写的输入框里，
      # 同窗口内还有别的输入框、或焦点停在按钮上时，明文会打进错误的地方。
      $focused = $null
      try { $focused = [System.Windows.Automation.AutomationElement]::FocusedElement } catch { }
      $hasFocus = ($null -ne $focused)
      $inWindow = $false
      $isEdit = $false
      $isReadOnly = $false
      $isPassword = $false
      $aid = ''
      $name = ''
      $ctype = ''
      #: 焦点结论来自哪一层：``system`` 是系统级 FocusedElement，``element`` 是
      #: 窗口内控件自报的 HasKeyboardFocus。两者在正常桌面上一致，在隔离桌面
      #: （沙箱每次执行新建一张 exebox-*）或壳层无前台窗口时只有后者可用。
      $source = 'system'
      if ($hasFocus) {
        # 沿父链上溯判断焦点是否属于目标窗口。不能用进程 ID：
        # 同一进程可能有多个窗口，按 pid 判会把「焦点在另一个窗口里」当成安全。
        $node = $focused
        for ($i = 0; $i -lt 64 -and $null -ne $node; $i++) {
          try {
            if ([int]$node.Current.NativeWindowHandle -eq [int]$env:CU_UIA_WINDOW) { $inWindow = $true; break }
            $node = [System.Windows.Automation.TreeWalker]::ControlViewWalker.GetParent($node)
          } catch { break }
        }
        try {
          $c = $focused.Current
          $aid = $c.AutomationId
          $name = $c.Name
          $ctype = $c.ControlType.ProgrammaticName
          $isPassword = $c.IsPassword
          $isEdit = ($ctype -eq 'ControlType.Edit' -or $ctype -eq 'ControlType.Document')
        } catch { }
        if ($isEdit) {
          try {
            $vp = $focused.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
            $isReadOnly = $vp.Current.IsReadOnly
          } catch { }
        }
      }
      # 系统级焦点不可用时的回落：直接问窗口内的控件「你有没有键盘焦点」。
      # 为什么必须回落到这一步：隔离桌面上 GetForegroundWindow() 恒为 0，
      # FocusedElement 只回一个没有键盘焦点的 Pane，`in_window` 于是恒为 False。
      # 而 WPF 侧控件自己清楚焦点在哪（HasKeyboardFocus=True）。不回落的直接
      # 后果是 type_text 在沙箱 / 无前台壳层里**永远**被自己的校验拦下——
      # 拒绝一切，比放行错的目标危害小，但等于这条路在那些环境里不可用。
      # 回落后仍拿不到焦点才如实报「不知道」。
      $fgWindow = 0
      try { $fgWindow = [int][CuDesktop]::GetForegroundWindow() } catch { }
      if (-not $inWindow) {
        $kbCond = New-Object System.Windows.Automation.PropertyCondition(
          $AE::HasKeyboardFocusProperty, $true)
        $kbEl = $null
        try { $kbEl = $root.FindFirst($TS::Descendants, $kbCond) } catch { }
        if ($null -ne $kbEl) {
          $hasFocus = $true
          $inWindow = $true
          $source = 'element'
          try {
            $kc = $kbEl.Current
            $aid = $kc.AutomationId
            $name = $kc.Name
            $ctype = $kc.ControlType.ProgrammaticName
            $isPassword = $kc.IsPassword
            $isEdit = ($ctype -eq 'ControlType.Edit' -or $ctype -eq 'ControlType.Document')
            $isReadOnly = $false
          } catch { }
          if ($isEdit) {
            try {
              $vp2 = $kbEl.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
              $isReadOnly = $vp2.Current.IsReadOnly
            } catch { }
          }
        }
      }
      # 窗口内「能接收文本」的控件数：焦点信息完全拿不到时，它是唯一还能用来判断
      # 「写下去会不会落到不确定的地方」的依据。
      $editable = 0
      $cond = New-Object System.Windows.Automation.OrCondition(
        (New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
        (New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Document)))
      try {
        foreach ($e in $root.FindAll($TS::Descendants, $cond)) {
          try {
            $ec = $e.Current
            if (-not $ec.IsEnabled -or $ec.IsOffscreen) { continue }
            $vp = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
            if ($vp.Current.IsReadOnly) { continue }
            $editable++
          } catch { }
        }
      } catch { }
      [ordered]@{
        ok = $true
        has_focus = $hasFocus
        in_window = $inWindow
        is_edit = $isEdit
        is_readonly = $isReadOnly
        is_password = $isPassword
        editable_count = $editable
        automation_id = $aid
        name = $name
        control_type = $ctype
        focus_source = $source
        foreground_window = $fgWindow
      } | ConvertTo-Json -Compress
    }
    default {
      [ordered]@{ ok = $false; error = 'BAD_ACTION'; message = $env:CU_UIA_ACTION } | ConvertTo-Json -Compress
    }
  }
} catch {
  # PowerShell 会把 .NET 方法内部抛的异常包成 MethodInvocationException，
  # 顶层类型永远是它，于是「控件不支持某个 Pattern」「值只读」这类**可预期**
  # 的结果全被归成 EXCEPTION、上层再报 INTERNAL。必须解包到最内层再分类。
  $inner = $_.Exception
  while ($inner -is [System.Management.Automation.MethodInvocationException] -and
         $null -ne $inner.InnerException) {
    $inner = $inner.InnerException
  }
  $kind = 'EXCEPTION'
  $msg = $inner.Message
  if ($inner -is [System.InvalidOperationException]) { $kind = 'NOT_SUPPORTED' }
  elseif ($inner -is [System.UnauthorizedAccessException]) { $kind = 'NOT_SUPPORTED' }
  [ordered]@{ ok = $false; error = $kind; message = $msg } | ConvertTo-Json -Compress
} finally {
  # 句柄不关会随每次调用泄漏一个桌面句柄（进程生命周期内累积）。
  # 线程已切到该桌面时不能关（那会让线程的桌面句柄失效），交给进程退出回收。
  if ($desktop -ne [IntPtr]::Zero -and -not $threadSwitched) { [void][CuDesktop]::CloseDesktop($desktop) }
}
"""


#: 常驻在命令行里的引导脚本，它从 stdin 读完剩下的 base64 再执行。
#: 为什么不能直接把 ``_PS_SCRIPT`` 塞进 ``-EncodedCommand``：base64(UTF-16-LE)
#: 是原长的 2.67 倍，脚本涨到 16k 字符后编码出 43.8k，超过 ``CreateProcess``
#: 32767 字符的命令行上限，报 ``WinError 206``。跨过上限唯一稳的办法是不把
#: 脚本放进命令行——引导脚本本身固定在 400 字符量级，永远够用。
_BOOTSTRAP = r"""
$b = [Console]::In.ReadToEnd().Trim()
$code = [System.Text.Encoding]::Unicode.GetString([System.Convert]::FromBase64String($b))
Invoke-Expression $code
"""


def _encode(script: str) -> str:
    """PowerShell 的 ``-EncodedCommand`` / stdin 通道统一用 base64(UTF-16-LE)。

    UTF-16-LE 是 ``-EncodedCommand`` 规定的编码；stdin 这条路上我们自己也用同一种，
    这样脚本里的中文注释不会因为控制台代码页被截成乱码。
    """
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


_BOOTSTRAP_ENCODED = _encode(_BOOTSTRAP)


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
    extra_env: dict[str, str] | None = None,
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
    if extra_env:
        env.update(extra_env)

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
                _BOOTSTRAP_ENCODED,
            ],
            input=_encode(_PS_SCRIPT),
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
    if error == "UNVERIFIED":
        # 控件自报可滚、Scroll() 也没抛异常，但进度百分比读不到（自绘列表常报 -1），
        # 因此无法回读验证。此时**既不声称成功也不报失败**：前者是数据造假，
        # 后者会诱发一次重复滚动。交给上层标 uncertain。
        return data
    if error in ("NOT_SCROLLABLE", "NOT_SCROLLED", "AT_EDGE"):
        raise _scroll_error(error, data, target)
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
    if error == "DESKTOP_MISMATCH":
        # 桌面打得开、窗口也在，但**不在那张桌面上**。报成 WINDOW_NOT_FOUND 会让
        # 调用方去反复 list_windows 找一个明明存在的窗口；真实处置只有两条：
        # 把 CU_UIA_DESKTOP 改成窗口所在的桌面，或把窗口挪到当前桌面。
        wanted = str(data.get("desktop") or "?")
        actual = str(data.get("actual_desktop") or data.get("window_desktop") or "?")
        raise ComputerUseError(
            ErrorCode.PLATFORM_UNSUPPORTED,
            f"窗口 {window_id} 不在桌面 {wanted!r} 上：它实际在 {actual!r}",
            f"把 CU_UIA_DESKTOP 设为 {actual!r} 后重试；"
            "或把目标窗口移到代理所在的桌面。注意读取与语义动作本身跨桌面可用，"
            "被这条拦住的是「显式指定的桌面与实际不符」；注入类动作（SendInput）"
            "才真的跨不过去",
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
    if error == "PASSWORD_FIELD":
        # 不能报成 ACTION_UNSUPPORTED：那看起来像「这个控件不支持赋值」，
        # 调用方会去换别的控件或降级成坐标点击——而这里的问题是「故意不做」。
        raise ComputerUseError(
            ErrorCode.RISKY_BLOCKED,
            f"元素 {target!r} 是密码框，拒绝通过 ValuePattern 写入",
            "改用 type_text 模拟真实键盘输入；密码类控件不进读值路径，写完也无法回读",
        )
    if error == "VALUE_NOT_APPLIED":
        # 控件接受了调用但忽略了写入（只读、校验器拒绝、自绘控件不吃 SetValue）。
        # 此时重试同样的操作不会成功，重写还可能把已经写进去的一半覆盖成另一半。
        actual = data.get("value")
        expected = data.get("expected")
        if data.get("reason") == "read_only":
            raise ComputerUseError(
                ErrorCode.RISKY_BLOCKED,
                f"元素 {target!r} 是只读的，拒绝写入（当前值 {actual!r}）",
                "只读控件不会因为重试变成可写；改用 type_text 走真实键盘输入，或换一个可编辑控件",
            )
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"元素 {target!r} 忽略了写入：期望 {expected!r}，回读得到 {actual!r}",
            "控件可能只读或有输入校验；先重新观察控件当前内容，不要直接重试",
        )
    if error == "RANGE_NOT_APPLIED":
        # 与 VALUE_NOT_APPLIED 同源，但发生在 RangeValuePattern 上：
        # 控件接受了 SetValue 却没改值（只读滑块、被外部状态锁住的调节器）。
        actual = data.get("value")
        expected = data.get("expected")
        if data.get("reason") == "read_only":
            raise ComputerUseError(
                ErrorCode.RISKY_BLOCKED,
                f"元素 {target!r} 的调节范围是只读的，拒绝步进（当前值 {actual!r}）",
                "只读调节器不会因为重试变成可写；确认它是否需要先解锁或被外部状态托管",
            )
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"元素 {target!r} 忽略了步进：期望 {expected!r}，回读得到 {actual!r}",
            "控件可能只读或被外部状态锁定；先重新观察当前值，不要直接重试",
        )
    if error == "RANGE_AT_EDGE":
        # 已经到上下界，SetValue 不抛异常也不改值。这不是执行失败：
        # 重试与降级都无用，值就是不能再变了。单列一个码让调用方能当终态结论。
        edge = str(data.get("edge") or "?")
        raise ComputerUseError(
            ErrorCode.AT_EDGE,
            f"元素 {target!r} 已经到{'最大' if edge == 'max' else '最小'}值 {data.get('value')!r}，"
            f"步长 {data.get('step')} 无法再{'增' if edge == 'max' else '减'}",
            "这是取值范围边界，不是执行失败：不需要重试，也不需要降级成按键",
        )
    raise ComputerUseError(
        ErrorCode.INTERNAL,
        f"UIA {action} 失败：{error}",
        message or "未提供详细信息",
    )


def _scroll_error(error: str, data: dict[str, Any], target: str | None) -> ComputerUseError:
    """把 ``ScrollPattern`` 的四种失败翻成有处置方向的错误。

    四种情形对调用方的含义完全不同，混成一个码会让排查方向全错：

    * ``NOT_SCROLLABLE`` —— 元素没有 ``ScrollPattern``，或自报两轴都不可滚，
      或请求的方向恰好不可滚。**该换目标或换通道**，重试同一目标没用。
    * ``AT_EDGE`` —— 滚动生效了，但已经到头/到尾。这是**幂等的好消息**：
      内容就这么多，不需要再滚，也不该降级成鼠标注入。
    * ``NOT_SCROLLED`` —— 控件收下了调用却没动。自绘列表不吃增量滚动时如此，
      可以降级成滚轮注入（要前台）或换 ``set_value`` 定位。
    * ``UNVERIFIED`` 不走这里（它在上面被放行成 uncertain）。
    """
    aid = str(data.get("automation_id") or target or "")
    ctype = str(data.get("control_type") or "")
    where = f"{aid!r}（{ctype}）" if ctype else f"{aid!r}"
    if error == "NOT_SCROLLABLE":
        return ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"元素 {where} 不支持在该方向滚动"
            f"（vertically_scrollable={data.get('vertically_scrollable')}, "
            f"horizontally_scrollable={data.get('horizontally_scrollable')}）"
            + (f"：{data.get('message')}" if data.get("message") else ""),
            "换一个真正可滚的祖先/容器（快照里带 scroll 动作的节点），"
            "或传 quiet=false 走滚轮注入",
        )
    if error == "AT_EDGE":
        return ComputerUseError(
            ErrorCode.AT_EDGE,
            f"元素 {where} 已经滚到边界（before_v={data.get('before_v')}, "
            f"after_v={data.get('after_v')}），没有更多内容",
            "这是内容边界，不是执行失败：不需要重试，也不需要降级成滚轮注入；"
            "要确认结果请重新 get_ui_tree 观察当前可见内容",
        )
    return ComputerUseError(
        ErrorCode.ACTION_UNSUPPORTED,
        f"元素 {where} 接受了滚动调用但没有位移"
        f"（before_v={data.get('before_v')}, after_v={data.get('after_v')}）",
        "该控件可能不吃 ScrollPattern 的增量（自绘列表常见）："
        "传 quiet=false 走滚轮注入，或先 focus 目标再滚",
    )


def snapshot(
    window_id: int,
    timeout: float = DEFAULT_TIMEOUT,
    max_nodes: int | None = None,
    text_limit: int | None = None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """返回窗口内全部 UIA 节点的扁平列表，以及是否因节点过多被截断。

    每个节点含 ``depth`` / ``automation_id`` / ``name`` / ``control_type`` /
    ``class_name`` / ``enabled`` / ``offscreen`` / ``is_password`` / ``bounds``，
    以及可选地 ``value``（只有非密码的 Edit / Document / ComboBox 才有）。
    ``depth`` 是相对窗口根的层级，调用方据此还原父子关系（UIA 侧遍历是
    深度优先前序，同一层的节点连续出现）。
    ``bounds`` 是屏幕物理像素。

    ``value`` 与 ``is_password`` 必须同时在输出里：只说「没有值」会让调用方
    把密码框当成空输入框，于是重复输入或判定登录失败。

    ``max_nodes`` / ``text_limit`` 为 ``None`` 时用脚本内置默认值
    （4000 / 1000），与历史行为一致。

    返回值第三项是截断原因：调用方需要知道是节点数满还是别的什么，
    否则只能盲目试不同的 ``max_nodes``。
    """
    extra: dict[str, str] = {}
    if max_nodes is not None and max_nodes > 0:
        extra["CU_UIA_MAX_NODES"] = str(int(max_nodes))
    if text_limit is not None and text_limit > 0:
        extra["CU_UIA_TEXT_LIMIT"] = str(int(text_limit))
    data = _run("snapshot", window_id, timeout=timeout, extra_env=extra or None)
    elements = data.get("elements") or []
    if isinstance(elements, dict):
        elements = [elements]
    reason = data.get("truncated_reason")
    return (
        [dict(item) for item in elements],
        bool(data.get("truncated")),
        str(reason) if reason else None,
    )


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


def scroll(
    window_id: int,
    automation_id: str | None = None,
    dy: int = 0,
    dx: int = 0,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """用 ``ScrollPattern`` 滚动，纯 IPC：不动光标、不改前台、不投系统事件。

    为什么非要有这条路：坐标通道的滚轮注入由**前台应用**接收，所以 ``quiet``
    模式下必须先抢前台。而「往下看一屏」是纯读取意图中最常见的一种，
    它不该以打扰用户为代价。``ScrollPattern.Scroll`` 是跨进程方法调用，与前台无关。

    ``dy > 0`` 向下看内容（与 ``vision.coords.parse_scroll`` 同向），
    ``dx > 0`` 向右；``|n| >= 3`` 按大增量（一屏），否则按小增量（一行）。

    ``automation_id`` 为空时滚窗口根：调用方只想「把这个窗口翻一页」，
    而窗口根通常没有 AutomationId。

    回读验证是这条路的核心：``Scroll()`` 滚到边界时**不抛异常只是不动作**，
    不回读就会把「一动不动」报成成功。所以结果里带 ``before_v`` / ``after_v``，
    两者相等即判失败（``AT_EDGE`` 表示本来就到底了，``NOT_SCROLLED`` 表示
    控件收下了调用但没动），``percent_known=false`` 时判 ``UNVERIFIED``。
    """
    return _run(
        "scroll",
        window_id,
        target=automation_id,
        timeout=timeout,
        extra_env={"CU_UIA_SCROLL": f"{int(dy)},{int(dx)}"},
    )


def read(window_id: int, automation_id: str, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """读取元素的 ``Name`` 与可选的 ``ValuePattern.Value``。

    UIA 没有通用的「文本」属性：计算器的结果放在 ``Name`` 里
    （形如“显示为 16”），编辑框放在 ``Value`` 里。两者都返回，由调用方取用。

    密码控件的 ``value`` 恒为 ``None``、``is_password`` 为真：这是有意的，
    「没读到」必须与「是空的」区分开，否则调用方会反复输入。
    """
    return _run("read", window_id, target=automation_id, timeout=timeout)


def focus_state(window_id: int, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """读窗口的键盘焦点状态，供 ``type_text`` 落点校验。

    字段：``has_focus`` / ``in_window`` / ``is_edit`` / ``is_readonly`` /
    ``is_password`` / ``editable_count`` / ``automation_id`` / ``name`` /
    ``control_type``。``has_focus=False`` 表示系统没有可用焦点（此时
    ``editable_count`` 是唯一还能用的判据）。
    """
    return _run("focus_state", window_id, timeout=timeout)


def assert_typing_target(
    window_id: int,
    automation_id: str | None = None,
    name: str | None = None,
) -> str:
    """确认「键盘输入会落进目标窗口里的可编辑控件」。返回一句可审计的说明。

    为什么必须校验：``type_text`` 走的是全局 Unicode 事件流，落点是**当前焦点控件**，
    而不是调用方传的 element_id。窗口在前台不代表焦点就在那个输入框里——同窗口还有
    别的输入框、焦点停在按钮上、焦点根本在另一个窗口，这三种情况下明文都会打进
    错误的地方，而且不会有任何报错。所以宁可拒绝，也不做「尽力写第一个」。

    ``name`` 只在 ``automation_id`` 缺失时参与比对：UIA 侧定位控件的回退顺序是
    「先 AutomationId，没有才用 Name」，校验必须跟着同一条顺序，否则「控件没有
    AutomationId」会把检查降级成「焦点在窗口内就行」——而那正是两个同名输入框
    并存、最需要拦住的情形。

    判据顺序与失败语义：
    1. 焦点控件 ≠ 目标元素 → 拒绝（调用方以为在写 A，实际写进 B）。
    2. 焦点不在目标窗口 → 拒绝（明文落到别的应用）。
    3. 焦点不是 Edit/Document、或只读 → 拒绝（按键会被当成快捷键/无效输入）。
    4. 完全没有焦点信息 → 窗口内**唯一**可编辑控件才放行，多个则拒绝。
    """
    data = focus_state(window_id)
    focused_id = str(data.get("automation_id") or "")
    focused_name = str(data.get("name") or "")

    if data.get("has_focus"):
        if not data.get("in_window"):
            raise ComputerUseError(
                ErrorCode.RISKY_BLOCKED,
                f"键盘焦点不在窗口 {window_id} 内（焦点控件 {focused_id!r}），"
                "文本会打进其他应用",
                "先把目标窗口切到前台并聚焦输入框（act action='focus'），或传 quiet=false 自行承担",
            )
        # 定位键顺序与 ``uia.actions._automation_id_of`` 一致（AutomationId → Name）。
        # 目标带标识而焦点控件不带时**不能放行**：连标识都没有的控件不可能是那个
        # 带标识的目标，按「不知道」处理比按「大概就是它」安全。
        expected = (automation_id or "").strip()
        actual = focused_id
        if not expected:
            expected = (name or "").strip()
            actual = focused_name
        if expected and expected != actual:
            raise ComputerUseError(
                ErrorCode.RISKY_BLOCKED,
                f"键盘焦点在 {actual or '（无标识控件）'}（{focused_name}），"
                f"不是要输入的元素 {expected!r}；盲打会把文本送进另一个控件",
                "先对该元素调用 act(action='focus')，或用 set_value 走 ValuePattern 赋值",
            )
        if not data.get("is_edit"):
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"焦点控件 {focused_id!r} 不是可编辑控件（{data.get('control_type')}），"
                "按键会被当作快捷键或无效输入",
                "先对该输入框调用 act(action='focus')，或用 set_value 直接赋值",
            )
        if data.get("is_readonly"):
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"焦点控件 {focused_id!r} 是只读的，输入不会生效",
                "确认控件是否可编辑；只读控件应改用读取/复制路径",
            )
        if data.get("is_password"):
            return f"焦点在密码框 {focused_id or focused_name}"
        return f"焦点在输入控件 {focused_id or focused_name}"

    # 没有任何焦点对象：UIA 侧问不出「写到哪」。此时只有「窗口内唯一一个可编辑控件」
    # 才不存在歧义——多个时按「写第一个」等于随机选一个，那不叫尽力而为。
    count = int(data.get("editable_count") or 0)
    if count == 1:
        return f"窗口内唯一可编辑控件（焦点查询不可用，count={count}）"
    raise ComputerUseError(
        ErrorCode.UNRESOLVABLE,
        f"无法确定键盘输入会落到哪个控件（窗口 {window_id} 内可编辑控件 {count} 个，焦点未知）",
        "先对目标输入框调用 act(action='focus') 显式置焦，或用 set_value 赋值",
    )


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
