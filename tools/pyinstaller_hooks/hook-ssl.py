"""Preserve the optional CA distrust list used by the build Python's ssl.py."""

from pathlib import Path
import ssl


# This Python build opens the file next to ssl.__file__ for every SSLContext.
# Stock Python installations don't need the additional resource.
distrust_list = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
datas = [(str(distrust_list), ".")] if distrust_list.is_file() else []
