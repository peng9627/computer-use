"""全局测试隔离。

最重要的一条：**测试绝不许写用户的真实审计日志**。

`dispatcher.dispatch` 现在每次动作都会落一行审计记录，而审计默认路径是
``~/.cache/computer-use/audit.jsonl``。不加隔离的话，跑一次测试就往用户的
取证文件里塞几百行假记录，真实的操作痕迹被淹没，等于把审计做废了。
"""

from __future__ import annotations

import os

import pytest

from computer_use import audit


@pytest.fixture(autouse=True, scope="session")
def _isolate_audit_file(tmp_path_factory):
    """把审计输出重定向到会话级临时目录。

    用 session 作用域 + 直接改 ``os.environ``：``audit_path()`` 每次调用都会
    重新读环境变量，因此这个改动对全部用例生效，也让「审计是否真的写盘」
    这类断言可以在自己的用例里用 monkeypatch 再覆盖一次。
    """
    target = tmp_path_factory.mktemp("audit") / "audit.jsonl"
    old = os.environ.get(audit.ENV_PATH)
    os.environ[audit.ENV_PATH] = str(target)
    yield target
    if old is None:
        os.environ.pop(audit.ENV_PATH, None)
    else:
        os.environ[audit.ENV_PATH] = old
