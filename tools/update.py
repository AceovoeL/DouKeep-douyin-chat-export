"""一键更新：下载最新代码包覆盖项目 → 装 Python 依赖 → 构建前端。

由控制面板「关于 → 更新」在后台运行，输出被重定向到 config/logs/update.log，面板里直接
显示这份日志。也可以手动执行：

    python tools/update.py

换代码只有一条路：**下载默认分支的代码包，解压后覆盖项目里的代码文件**。用本项目的人
拿到的目录里没有 `.git`（ZIP 解压、或从别的电脑整体拷过来的），所以「靠 git 拉代码」
那条路从来就用不上，留着只会多一种出错的方式。代码包从 GitHub 官方地址下载（公开仓库
匿名就能下；只有把项目放回你自己的**私有仓库**时，才要先在面板「关于」页填那个只读
Token，见 ``common/github_auth.py``），下载过程会**边下边报进度**，免得看着像卡死。

覆盖时只碰**仓库里的代码文件**：``data/``（聊天数据库、下载的媒体）、``config/``
（面板设置、登录态、日志）、``venv/``、``frontend/node_modules/`` 都不会被覆盖；
被替换掉的旧文件会先备份到 ``config/update-backups/<时间戳>/``，覆盖中途出错时原样恢复。

每一步失败都会立刻停下并返回非零退出码（GitHub Actions 的 CI 是独立的一层，
这里只管把代码和构建产物换成最新）。

**重启由面板负责，不在这个脚本里**：面板跑完本脚本、确认成功之后，会交给
``tools/restart_server.py`` 把后端重新拉起来（见 control_panel.py 里的自动重启那一段）。
所以从面板点的更新是「点一下、等一会儿、页面自己刷新成新版本」；手动在命令行运行本
脚本时没人做这件事，跑完要自己重启一次服务。

面板「日志 → 重启服务」不换代码，只做「停服务 → 重建前端 → 起服务」，它复用这里的
``build_frontend()``（装前端依赖 + ``npm run build``）—— 所以那段逻辑别写成一次性的。
"""
import argparse
import io
import os
import re
import shutil
import http.client
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(REPO_ROOT, "frontend")

# 直接跑 `python tools/update.py` 时 sys.path[0] 是 tools/，项目自己的模块要手动挂上。
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from common import github_auth, version  # noqa: E402  (必须在 sys.path 调整之后)


def step(message: str) -> None:
    print(f"\n=====> {message}", flush=True)


def run(args: list[str], *, cwd: str = REPO_ROOT, shell: bool = False,
        timeout: float | None = None) -> int:
    """跑一条命令并返回退出码；``timeout`` 秒还没结束就中止它（按失败算）。

    超时是给「重启服务」那条路准备的：那时旧服务已经停了，npm 要是卡住不返回，
    服务就永远起不来 —— 宁可算它失败、把服务先拉回来，也不能无限等下去。
    """
    printable = " ".join(args) if not shell else str(args)
    print(f"$ {printable}", flush=True)
    try:
        proc = subprocess.run(args, cwd=cwd, shell=shell, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"[-] 这条命令超过 {timeout:.0f} 秒还没结束，已中止：{printable}", flush=True)
        return 1
    return proc.returncode


def fail(message: str, code: int = 1) -> int:
    print(f"[-] {message}", flush=True)
    return code


#: 老面板还在用的退出码（工作区有改动）。现在只有「下载代码包覆盖」一条路，脚本不会再
#: 返回它；留着这个常量是为了面板那边的比较不会因为找不到名字而报错。
EXIT_DIRTY = 2


def npm_command() -> list[str]:
    """Windows 上 npm 是 npm.cmd，直接调用 .cmd 需要 shell。"""
    if os.name == "nt":
        return ["npm.cmd"]
    return ["npm"]


#: 国内直连 npm 官方源经常超时（装到一半断掉），默认用国内镜像。
NPM_REGISTRY = "https://registry.npmmirror.com"


def vite_available() -> bool:
    """前端依赖是否真的装好了（以 vite 可执行文件为准）。

    只判断 node_modules 目录存在是不够的：目录可能残缺（从别的电脑整体复制过来，
    或者上次 npm install 被网络中断），那时目录在、vite 却没有，构建会报
    「'vite' 不是内部或外部命令」。
    """
    bin_dir = os.path.join(FRONTEND_DIR, "node_modules", ".bin")
    names = ("vite.cmd",) if os.name == "nt" else ("vite",)
    return any(os.path.exists(os.path.join(bin_dir, name)) for name in names)


# ── 换代码：下载代码包覆盖 ───────────────────────────────────────────────────

#: GitHub API 的仓库接口前缀
GITHUB_API = "https://api.github.com"

#: 代码包**只从 GitHub 官方下载**，不用任何第三方镜像。
#:
#: 源码包没有官方公布的校验值，镜像给什么就只能信什么；而这份代码下载完会覆盖到项目根、
#: 更新完还会自动重启执行。所以下载地址只有 GitHub 官方这一家，慢一点认了。
#:
#: 下载代码包的超时时间（秒）。代码包只有几 MB，国内直连最坏也就一两分钟。
DOWNLOAD_TIMEOUT = 180

#: 同一个地址最多试几次。`10054 远程主机强迫关闭了一个现有的连接` 这类断法在国内
#: 直连 GitHub 时很常见，隔两秒重试一次往往就过了 —— 比直接判失败、让用户自己再点一次好。
DOWNLOAD_ATTEMPTS = 2

#: 两次尝试之间等多久（秒）。
DOWNLOAD_RETRY_DELAY = 2.0

#: 下载时每次读多少字节
DOWNLOAD_CHUNK = 64 * 1024
#: 下载进度按百分比报，每隔这么多个百分点打一行（日志框只看最后几十行，不能每读一块
#: 就刷一行，否则真正有用的报错会被刷没）
DOWNLOAD_REPORT_STEP = 5
#: 服务端没给 Content-Length、总大小未知时，至少隔这么久报一行
DOWNLOAD_REPORT_SECONDS = 3.0


def format_size(num_bytes: float) -> str:
    """把字节数写成人看的大小（KB / MB）。"""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / 1024 / 1024:.1f} MB"
    return f"{num_bytes / 1024:.0f} KB"


def response_length(response) -> int:
    """响应体一共多少字节；服务端没给 Content-Length（分块传输）时返回 0。"""
    try:
        value = int(response.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def archive_source_url(slug: str, branch: str) -> str:
    """GitHub 官方的分支代码包地址（会 302 到 codeload）。"""
    return f"https://github.com/{slug}/archive/refs/heads/{branch}.zip"


def api_archive_url(slug: str, branch: str) -> str:
    """GitHub API 的 zipball 接口 —— 唯一认凭据的下载地址（私有仓库只能走这条）。"""
    return f"{GITHUB_API}/repos/{slug}/zipball/{branch}"


def archive_candidates(slug: str, branch: str, token: str) -> list[tuple[str, str, bool]]:
    """按尝试顺序给出 (名字, 地址, 能否带凭据)。

    只用 GitHub 官方的两个地址：
    1. `github.com` 的分支代码包（公开仓库匿名就能下）；
    2. `api.github.com` 的 zipball —— 唯一认凭据的地址，只有填了 Token 才轮到它
       （私有仓库靠它，公开仓库基本用不上）。
    没有第三方镜像，也不打算加：下载下来的代码会被直接执行，来源只能是 GitHub 自己。
    """
    sources = [("GitHub 官方", archive_source_url(slug, branch), False)]
    if token:
        sources.append(("GitHub 官方 API", api_archive_url(slug, branch), True))
    return sources


def download_archive(url: str, token: str = "", label: str = "",
                     timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    """下载 ``url`` 上的代码包，返回 zip 的原始字节；``token`` 为空就是不认证地下载。

    凭据只发给 api.github.com：github.com 是别人家的地址，把 Token 递过去等于白送，
    所以只有调用方明确允许时才带（见 ``archive_candidates``）。

    **边下边报进度**：这一步在国内网络上可能耗掉半分钟以上，日志里一直没动静的话
    用户会以为卡死了。每读一块就更新「已下载多少 / 共多少（百分之几）」，
    但只按一定的间隔打行，免得把日志刷爆。
    """
    headers = {
        "Accept": "*/*",
        "User-Agent": "douyin-chat-export-updater",
    }
    if token:                       # 只有官方 API 认这个头；公开仓库不带也能下
        headers["Accept"] = "application/vnd.github+json"
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    started = time.monotonic()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        total = response_length(response)
        hint = f"（共 {format_size(total)}）" if total else "（总大小未知）"
        print(f"[i] 正在使用 {label or '下载源'}下载代码包{hint}…", flush=True)
        parts: list[bytes] = []
        done = 0
        next_step = DOWNLOAD_REPORT_STEP
        last_report = started
        while True:
            chunk = response.read(DOWNLOAD_CHUNK)
            if not chunk:
                break
            parts.append(chunk)
            done += len(chunk)
            now = time.monotonic()
            if total:
                percent = done * 100 // total
                if percent >= next_step or done >= total:
                    print(f"    已下载 {percent}%  {format_size(done)} / {format_size(total)}", flush=True)
                    next_step = percent + DOWNLOAD_REPORT_STEP
                    last_report = now
            elif now - last_report >= DOWNLOAD_REPORT_SECONDS:
                print(f"    已下载 {format_size(done)}…", flush=True)
                last_report = now

        data = b"".join(parts)
    elapsed = max(0.001, time.monotonic() - started)
    speed = len(data) / elapsed / 1024
    print(
        f"[+] 下载完成：{format_size(len(data))}，用时 {elapsed:.0f} 秒（{speed:.0f} KB/s）",
        flush=True,
    )
    return data


def archive_prefix(infos: list[zipfile.ZipInfo]) -> str:
    """代码包最外层那层目录名（形如 ``AceovoeL-DouKeep-douyin-chat-export-1a2b3c4/``）。

    GitHub 的 zipball 总是把所有文件裹在一层以 commit 短 sha 结尾的目录里，
    解压时必须把它剥掉，否则代码会被铺到子目录里、白白多一层没人读的路径。
    认不出来（例如包里根目录直接就是文件）时返回空串，表示没有外层目录。
    """
    heads: set[str] = set()
    for info in infos:
        name = info.filename.lstrip("/")
        head, sep, _ = name.partition("/")
        if sep:
            heads.add(head + "/")
        elif name:
            heads.add("")                 # 根目录下直接有文件 → 没有外层目录
    if len(heads) == 1:
        return heads.pop()
    return ""


def restore_exec_bit(path: str, info: zipfile.ZipInfo) -> None:
    """还原 Unix 可执行位。

    zip 格式没有专门的权限字段，但 zipfile 会把 Unix mode 塞进 ``external_attr``
    的高 16 位。不还原的话（zipfile 自己解压也不管），``start.sh`` / ``stop.sh``
    下载下来就没有执行权限。
    """
    if os.name == "nt":
        return
    mode = (info.external_attr >> 16) & 0o777
    if mode & 0o111:
        os.chmod(path, 0o755)


def extract_archive(data: bytes, dest: str) -> int:
    """把代码包解压到 ``dest``，返回写出的文件数。

    先落到临时目录、再整体覆盖项目，是为了「下载/解压坏掉时项目里的文件一点没动」。
    包里的路径会做越界检查：``../`` 这种指到目标目录外面的路径直接报错。
    """
    root = os.path.abspath(dest)
    written = 0
    total = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        prefix = archive_prefix(infos)
        for info in infos:
            name = info.filename
            if name.endswith("/"):        # 目录条目，写文件时自然会建出来
                continue
            relative = name[len(prefix):] if prefix and name.startswith(prefix) else name
            if not relative:
                continue
            target = os.path.abspath(os.path.join(root, *relative.split("/")))
            if target != root and not target.startswith(root + os.sep):
                raise ValueError(f"代码包里有越界路径：{name}")
            total += max(0, info.file_size)
            if total > ARCHIVE_MAX_TOTAL_BYTES:
                raise ValueError(f"代码包解压后超过 {ARCHIVE_MAX_TOTAL_BYTES // 1048576} MB，已放弃")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as handle:
                shutil.copyfileobj(source, handle)
            restore_exec_bit(target, info)
            written += 1
    return written


#: 覆盖代码时永远不碰的目录（相对项目根）。它们是用户自己的东西：聊天记录、设置、
#: 登录态、虚拟环境、前端依赖。代码包里本来也不该有它们，但这里不依赖那个假设。
_MERGE_SKIP_DIRS = ("data", "config", "venv", ".git", "node_modules")

#: 解压代码包的总字节上限：官方包只有几 MB，给到 200MB 既不会误伤正常包，
#: 也能挡住「一个超大压缩包把磁盘写满」。
ARCHIVE_MAX_TOTAL_BYTES = 200 * 1024 * 1024


def merge_tree(source: str, target: str, backup_root: str | None = None) -> int:
    """把 ``source`` 整棵树覆盖到 ``target`` 上（同名文件直接覆盖），返回写入数。

    只覆盖不删除：远端删掉的老文件会留在本地（没有任何东西引用它，不影响运行）。

    ``backup_root`` 给了的话，被覆盖前的原文件先拷到 ``backup_root`` 下的同名位置，
    之后用 :func:`restore_tree` 原样恢复 —— 覆盖中途失败时项目不会停在「一半新一半旧」。
    """
    written = 0
    for current, dirs, files in os.walk(source):
        relative = os.path.relpath(current, source)
        parts = [] if relative == "." else relative.split(os.sep)
        if any(part in _MERGE_SKIP_DIRS for part in parts):
            dirs[:] = []
            continue
        directory = target if relative == "." else os.path.join(target, relative)
        os.makedirs(directory, exist_ok=True)
        for name in files:
            source_path = os.path.join(current, name)
            target_path = os.path.join(directory, name)
            if backup_root:
                backup_path = os.path.join(backup_root, relative, name)
                if os.path.isfile(target_path):
                    os.makedirs(os.path.dirname(backup_path), exist_ok=True)
                    shutil.copy2(target_path, backup_path)
            shutil.copy2(source_path, target_path)
            written += 1
    return written


def restore_tree(backup_root: str, target: str) -> int:
    """把 ``backup_root`` 里的文件原样拷回 ``target``；返回恢复的文件数。"""
    restored = 0
    for current, _dirs, files in os.walk(backup_root):
        relative = os.path.relpath(current, backup_root)
        directory = target if relative == "." else os.path.join(target, relative)
        os.makedirs(directory, exist_ok=True)
        for name in files:
            shutil.copy2(os.path.join(current, name), os.path.join(directory, name))
            restored += 1
    return restored


def version_on_disk() -> str:
    """读磁盘上的版本号（进程里 import 的那份在覆盖之后已经过时了）。"""
    path = os.path.join(REPO_ROOT, "common", "version.py")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return version.VERSION
    found = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return found.group(1) if found else version.VERSION


class ArchiveDownloadError(RuntimeError):
    """GitHub 官方地址一个都没拿到代码包（网络不通 / 超时 / 回来的不是 zip）。"""


def download_code_archive(slug: str, branch: str, token: str) -> bytes:
    """从 GitHub 官方下载代码包，拿到完整 zip 就返回；实在拿不到才报错。

    顺序见 ``archive_candidates``：官方分支代码包 → 官方 API（填了 Token 才有这一步）。
    每一步都会重试 ``DOWNLOAD_ATTEMPTS`` 次，日志里写清楚「正在试第几次」——
    日志只能说真话：没有第二个地址可用时就直说下载失败，不再写「换下一个下载源」。
    """
    candidates = archive_candidates(slug, branch, token)
    failures: list[str] = []
    last_error: Exception | None = None
    for index, (name, url, usable_token) in enumerate(candidates):
        has_next = index + 1 < len(candidates)
        for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
            try:
                data = download_archive(url, token if usable_token else "", name,
                                        timeout=DOWNLOAD_TIMEOUT)
            except urllib.error.HTTPError as exc:
                last_error = exc
                failures.append(f"{name} 返回 HTTP {exc.code}")
                print(f"[-] {name}返回 HTTP {exc.code}", flush=True)
                # 4xx 里除了限流（429）、超时（408）都是「再试也没用」：凭据不对、仓库没有
                if exc.code < 500 and exc.code not in (408, 429):
                    break
                if attempt < DOWNLOAD_ATTEMPTS and _wait_before_retry(name, attempt):
                    continue
                break
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                last_error = exc
                failures.append(f"{name} 连不上")
                print(f"[-] {name}连不上（{exc}）", flush=True)
                if attempt < DOWNLOAD_ATTEMPTS and _wait_before_retry(name, attempt):
                    continue
                break
            if not data.startswith(b"PK"):
                failures.append(f"{name} 返回的不是代码包")
                print(f"[-] {name}返回的不是代码包", flush=True)
                break
            return data
        if has_next:
            print(f"[i] 换成{candidates[index + 1][0]}再试", flush=True)
            continue
    if isinstance(last_error, urllib.error.HTTPError):
        raise last_error
    raise ArchiveDownloadError("；".join(failures) or "连不上 GitHub")


def _wait_before_retry(name: str, attempt: int) -> bool:
    """重试前等一会儿并说明原因；返回 True 表示可以接着试。"""
    print(f"[i] {name}这次没连上，{DOWNLOAD_RETRY_DELAY:.0f} 秒后重试"
          f"（第 {attempt + 1}/{DOWNLOAD_ATTEMPTS} 次）", flush=True)
    time.sleep(DOWNLOAD_RETRY_DELAY)
    return True


def archive_auth_hint() -> str:
    """下不到代码包时提示该去哪儿补什么。

    公开仓库匿名就能下载，所以走到这里基本就是「私有仓库没填凭据」，或者「填的凭据
    读不到这个仓库」。这两种提示要分开，别让人以为 Token 丢了、又去粘一遍。
    """
    if github_auth.load():
        return "凭据可能无效，或没有这个仓库的读取权限"
    return "仓库如果是私有的，请在面板「关于 → 私有仓库凭据」里填写只读 Token"


def update_code_via_archive() -> int:
    """更新只有这一条路：下载代码包 → 解压 → 覆盖项目里的代码文件。"""
    step("下载代码包覆盖项目里的代码文件")
    print("[i] 项目里的代码文件会被换成最新版；data/、config/、venv/、"
          "frontend/node_modules/ 不会被覆盖，被替换的旧文件会先备份一份。", flush=True)

    token = github_auth.load()
    slug = version.REPOSITORY_SLUG
    branch = version.REPOSITORY_BRANCH
    # 不分「先检查有没有 Token」：公开仓库匿名就能下，拿不到代码包时再回头提示填凭据
    step(f"下载 {slug} 的 {branch} 分支代码包")
    try:
        data = download_code_archive(slug, branch, token)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            return fail(f"下载失败（HTTP {exc.code}）：{archive_auth_hint()}，或手动下载最新代码覆盖本目录")
        return fail(f"下载失败（HTTP {exc.code}），请稍后重试")
    except (ArchiveDownloadError, OSError, TimeoutError) as exc:
        return fail(f"下载失败：{exc} —— 检查网络后重试")
    # 下载进度和「下载完成」都由 download_archive 自己打（它才知道总大小和耗时）

    step("解压并覆盖项目里的代码文件")
    staging = tempfile.mkdtemp(prefix="douyin-update-")
    # 备份放在项目自己的 config/ 里（不在代码包里、不会被覆盖、用户找得到）。
    backup_root = os.path.join(
        REPO_ROOT, "config", "update-backups",
        time.strftime("%Y%m%d-%H%M%S"),
    )
    merged = False
    try:
        unpacked = extract_archive(data, staging)
        os.makedirs(backup_root, exist_ok=True)
        written = merge_tree(staging, REPO_ROOT, backup_root=backup_root)
        merged = True
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        if merged:
            return fail(f"覆盖失败：{exc} —— 请重试，必要时手动下载最新代码")
        return fail(f"解压失败：{exc} —— 请重试，必要时手动下载最新代码")
    except Exception as exc:                       # noqa: BLE001 —— 覆盖到一半出错要回滚
        try:
            restored = restore_tree(backup_root, REPO_ROOT)
            print(f"[!] 覆盖中途出错（{exc}），已把 {restored} 个文件恢复成更新前的样子", flush=True)
        except OSError as restore_exc:
            print(f"[!] 恢复失败（{restore_exc}），更新前的文件在 {backup_root}", flush=True)
        return fail(f"解压或覆盖失败：{exc} —— 请重试，必要时手动下载最新代码")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(f"[i] 代码包里 {unpacked} 个文件，已写入 {written} 个；"
          "远端删掉的老文件会留在本地（不影响运行）", flush=True)
    print(f"[i] 被覆盖的旧文件备份在 {backup_root}（更新没问题的话可以删掉）", flush=True)
    print(f"[+] 代码已更新到 v{version_on_disk()}", flush=True)
    return 0




#: 构建前端最多等多久（秒）：npm install / vite build 卡在网络上时不能无限等下去。
#: 面板「日志 → 重启服务」是**先把服务停掉再构建**的，卡在这里等于服务一直不回来。
FRONTEND_BUILD_TIMEOUT = 900
#: 装 Python 依赖最多等多久（秒）。
PIP_INSTALL_TIMEOUT = 600


def build_frontend() -> int:
    """装前端依赖（缺了才装）+ 构建前端产物；返回 0 表示成功。

    这段本来长在 ``install_and_build`` 里，「一键更新」和面板的「重启服务」都要它，
    所以单独拎出来共用：两边都必须是「依赖缺了先装、再构建」，只判断
    ``node_modules`` 目录在不在是不够的（目录可能残缺，见 ``vite_available``）。
    """
    if not vite_available():
        step("安装前端依赖 npm install")
        # 国内直连官方源常超时，先走镜像源，失败再回退官方源。
        if run(npm_command() + ["install", "--registry=" + NPM_REGISTRY],
               cwd=FRONTEND_DIR, shell=(os.name == "nt"),
               timeout=FRONTEND_BUILD_TIMEOUT) != 0:
            print("[-] 镜像源安装失败，换官方源再试一次", flush=True)
            if run(npm_command() + ["install"],
                   cwd=FRONTEND_DIR, shell=(os.name == "nt"),
                   timeout=FRONTEND_BUILD_TIMEOUT) != 0:
                return fail("npm install 失败，请检查网络与 Node.js 版本（需要 20.19+ 或 22.12+）")
        if not vite_available():
            return fail("依赖装完仍找不到 vite，请检查 frontend/package.json 的 devDependencies 是否包含 vite")

    step("构建前端 npm run build")
    if run(npm_command() + ["run", "build"], cwd=FRONTEND_DIR, shell=(os.name == "nt"),
           timeout=FRONTEND_BUILD_TIMEOUT) != 0:
        return fail("npm run build 失败，前端界面未更新")
    return 0


def install_and_build() -> int:
    """代码换好之后的公共步骤：装 Python 依赖 → 构建前端。"""
    # ── 3. Python 依赖（依赖没变化时这一步等于空跑） ──
    step("安装 Python 依赖")
    # 必须有超时：PyPI 镜像半开连接、或者 pip 在等输入时，会让「一键更新」永远停在这一步，
    # 而这时代码已经换完了。超时后提示可照做的命令。
    if run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
           timeout=PIP_INSTALL_TIMEOUT) != 0:
        return fail("pip install 失败或超过 10 分钟没结束，请检查网络后重试"
                    "（也可以手动执行 pip install -r requirements.txt）")

    # ── 4. 前端依赖 + 构建 ──
    if build_frontend() != 0:
        return 1

    step("更新完成")
    print("[+] 代码与前端产物都已更新。面板发起的更新接下来会自动重启服务；"
          "手动运行时请自己重启一次后端服务，新前端才会生效", flush=True)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="下载最新代码包覆盖项目并重建前端")
    # 这两个开关是给老的调用方留的（面板早先会带 --allow-dirty / --archive 调本脚本）。
    # 现在只有「下载代码包覆盖」这一条路，它们什么都不做，留着是为了老面板不会因为
    # 不认识的参数直接报错。
    parser.add_argument("--allow-dirty", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--archive", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    parse_args(argv)
    code = update_code_via_archive()
    if code:
        return code
    return install_and_build()


if __name__ == "__main__":
    sys.exit(main())
