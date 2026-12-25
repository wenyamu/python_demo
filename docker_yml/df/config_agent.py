#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Supervisor配置管理独立Agent，每个节点部署一个，和进程监控监听器完全独立
"""
import os, io, sys, json, re

import glob
import argparse
import tempfile
import configparser
from supervisor.options import UnhosedConfigParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
from supervisor.xmlrpc import SupervisorTransport
from xmlrpc.client import ServerProxy, Fault
import logging
import datetime
import subprocess, shutil

logger = logging.getLogger("agent")  # logger 名，便于定位来源
logger.setLevel(logging.INFO)        # 设为 INFO 后 info/warning/error 全支持
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
logger.addHandler(handler)


# 默认主配置文件
MAIN_CONF = "/etc/supervisor/supervisord.conf"
# 兜底通配符：仅当主配置没有 [include] 段、且未用 --conf-globs 显式指定时使用
CONF_GLOBS = ["/etc/supervisor/conf.d/*.conf", "/etc/supervisor/conf.d/*.ini"]
# 子配置来源：include(主配置解析) / cli(命令行) / default(兜底)
CONF_GLOBS_SOURCE = "default"


# --- 获取配置文件的配置项数据 ---
def get_configuration_data(main_conf=MAIN_CONF):
    """
    解析 ini 规范的配置文件
    返回结构:
    {
      "unix_http_server": {"file": "/tmp/supervisor.sock", "chmod": "0700"},
      "program:xxx":      {"command": "...", "autostart": "true", ...},
      "eventlistener:yyy":{"command": "...", "events": "PROCESS_STATE", ...},
      "inet_http_server": {"port": "0.0.0.0:8000","username": "admin","password": "admin"},
      "group:zzz":        {"programs": "1-flask_app80,2-flask_app443"},
      "eventlistener":    {"yyy",...},
      "program":          {"xxx",...},
      ...
    }
    """
    cp = configparser.RawConfigParser(
        strict=False,# False 表示让解析器容忍"重复项"，不报错
        comment_prefixes=("#", ";"),       # 行首注释（默认就有）
        inline_comment_prefixes=("#", ";") # 行内#/;后面的内容自动识别为注释
    )
    
    # 1、第一次先读取主配置文件，先检测有没有[include]配置项
    cp.read([main_conf])
    
    # logger.info(f"获取到段名：{cp.sections()}")#['unix_http_server', 'supervisord', 'program:xxx', 'group:yyy', 'eventlistener:zzz', ...]
    # logger.info(f'获取到段名的配置项：{cp.options("group:ffmpeg")}')#['programs']
    # logger.info(f'获取到段名的配置项：{cp.options("include")}')#['files']
    # logger.info(f'获取到段名的配置项的字段列表：{cp.items("include")}')#[('files', '/etc/supervisor/conf.d/*.ini     /aaa/xxx.ini')]
    logger.info(f'获取到段名的配置项的值：{cp.get("include", "files")}')#/abc/*.ini /aaa/xxx.conf
    # logger.info(f'获取到段名的配置项的值：{cp.get("unix_http_server", "file")}')#/tmp/supervisor.sock
    
    ''''''
    # 2、files=/abc/*.ini   /aaa/xxx.conf，不管中间有多少个空格，自动合并作为一个分隔符
    # fallback="" 表示读取不到时的默认值
    include_files = cp.get("include", "files", fallback="").split() # ['/abc/*.ini', '/aaa/xxx.conf']
    # logger.info(f'include段名files配置项：{include_files}')
    
    if include_files:
        # 3、在“具体路径”和“通配符路径”中，过滤掉不合法的文件，得到"真实存在"的一份路径列表
        include_list = [f for g in include_files for f in glob.glob(g)]
        # logger.info(f'新追加的列表：{include_list}')
        
        # （可选）去重，重复也没有关系 cp.read() 可以自动处理
        include_list = list(dict.fromkeys(include_list))
        # logger.info(f'去重后的列表：{include_list}')
    else:
        include_list = []
    
    # 4、第二次追加读取
    cp.read(include_list)
    
    all_sections = cp.sections()#['unix_http_server', 'supervisord', 'program:xxx', 'group:yyy', 'eventlistener:zzz', ...]
    
    #监听器名称集合
    eventlistener_set = {s.split(":", 1)[1] for s in all_sections if s.startswith("eventlistener:")}
    
    #普通进程名称集合（不带组名的进程名称）
    program_set = {s.split(":", 1)[1] for s in all_sections if s.startswith("program:")}
    
    #FastCGI进程名称集合（不带组名的进程名称）
    fcgi_program_set = {s.split(":", 1)[1] for s in all_sections if s.startswith("fcgi-program:")}
    
    
    # 5、 组装结果
    result = {}
    for sec in all_sections:
        opts = {}
        for k, v in cp.items(sec):
            opts[k] = v
        result[sec] = opts
    
    # 加入 监听器名称集合 与 普通进程名称集合（不带组名的进程名称）
    result["eventlistener"] = eventlistener_set
    result["program"]       = program_set
    result["fcgi-program"]  = fcgi_program_set
    
    return result


conf_data = get_configuration_data()


EVENTLISTENER = conf_data.get("eventlistener")#监听器名称集合
PROGRAM       = conf_data.get("program")      #普通进程名称集合（不带组名的进程名称）
FCGI_PROGRAM  = conf_data.get("fcgi-program") #FastCGI进程名称集合（不带组名的进程名称）
SOCK_FILE     = conf_data.get("unix_http_server").get("file")#socket文件地址

logger.info(f"监听器集合：{EVENTLISTENER}")

class SupervisorProxy:
    
    def __init__(self, target=SOCK_FILE, username=None, password=None):
        # target: /tmp/supervisor.sock（本地socket） 或 http://用户:密码@localhost:端口/RPC2
        self.target = target
        self.username = username
        self.password = password
        self.rpc = None
        self._connect()
        
    def _connect(self):
        # 看后缀：.sock 走 socket，在[unix_http_server]中配置；
        # 否则走 TCP 逻辑，在[inet_http_server]中配置
        if self.target.endswith(".sock"):
            
            # unix socket [unix_http_server] 没有 host/port，凭据由 transport 传递；
            # 每次重连都新建 transport，避免复用已断开的旧连接
            transport = SupervisorTransport(
                self.username, self.password, f"unix://{self.target}"
            )
            
            #ServerProxy 这个类是先有"用 HTTP 连远程"的设计、后来才允许替换 transport 的，所以它永远要求你给一个 HTTP 形式的地址作为占位符，哪怕实际走的是本地 socket 文件。这个不一致是标准库留下来的，不是你配置写错了。
            self.rpc = ServerProxy("http://localhost/RPC2", transport=transport)
        else:
            #[inet_http_server] 此时不需要用户名和密码传参，因为url中已经带上了
            # http://用户:密码@localhost:端口/RPC2
            self.rpc = ServerProxy(self.target)
    
    def _retry(self, func, *args, **kwargs):
        """RPC 失败时自动重连一次"""
        try:
            return func(*args, **kwargs)
        except Exception as e:
            self._connect()
            return func(*args, **kwargs)
    
    
    def get_all_processes(self):
        """获取所有进程完整信息
        """
        
        def get_section_name(group, name):
            """
            支持以下配置段
            [program:abc_test1]
            command = tail -f /dev/null
            numprocs = 2
            process_name=%(program_name)s@%(process_num)02d
            
            Supervisor 里 numprocs 多副本的进程名带编号（abc_test1@00），全称是 abc_test1:abc_test1@00，或者自定义分组后是 ggg:abc_test1@00, 而配置段只有一种写法 program:abc_test1，需要剥掉编号才能匹配对上正确的段名。
            
            """
            
            #删掉名字末尾以「一个分隔符 + 一串数字」结尾的部分，例如：abc_test1@00 abc_test1_01 abc_test1-02 abc_test1.03 变成 abc_test1，如果不满足匹配规则，就返回原字符串
            # re.sub(匹配规则, 替换成什么, 原字符串)，第二参是空串 ''，等于把匹配到的部分删掉：
            name = re.sub(r'[@_\-.]\d+$', '', name)
            
            #监听器不支持自定义分组，所以监听器的组名与进程名天然一样，所以这里使用 name 也是一样的
            if group in EVENTLISTENER:
                sectionName = f'eventlistener:{group}'
                return "eventlistener", sectionName
            
            #普通进程
            if group in PROGRAM or name in PROGRAM:
                sectionName = f'program:{name}'
                return "program", sectionName
            
            #FastCGI进程
            if group in FCGI_PROGRAM or name in FCGI_PROGRAM:
                sectionName = f'fcgi-program:{name}'
                return "fcgi-program", sectionName
                
            return "", ""
        
        try:
            procs = self._retry(self.rpc.supervisor.getAllProcessInfo)
            result = []
            
            for p in procs:
                full_name = f"{p['group']}:{p['name']}" if p["group"] != p["name"] else p["name"]
                
                processType, sectionName = get_section_name(p["group"], p["name"])
                
                result.append({
                    "name":           p["name"],
                    "group":          p["group"],
                    "full_name":      full_name,
                    "state":          p["state"], #状态数字编号
                    "statename":      p["statename"], #状态名称
                    "pid":            p["pid"],
                    "description":    p.get("description", ""),
                    "stderr_logfile": p.get("stderr_logfile", ""),
                    "stdout_logfile": p.get("stdout_logfile", ""),
                    "process_type":   processType, #判断进程种类
                    "section_name":   sectionName, #配置文件的段名
                    "diy":            conf_data.get(sectionName, "").get("ddd", ""),#段中的自定义的配置项
                })
            return result
        except Exception as e:
            return []


sup = SupervisorProxy()


def _atomic_write(path, content):
    """原子写文件，避免损坏配置"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        # 保留原文件权限
        if os.path.exists(path):
            st = os.stat(path)
            os.chmod(tmp, st.st_mode)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _clean_value(v):
    """清理值的注释和空白
    配置项 = 配置值，后面如果有注释必须空一格，然后分号或井号才算注释，不然会被当成配置值，例如：
    a=b ;我是正确的注释方式
    c=d ; 我也是正确的注释方式
    e=f; 我是不正确的注释方式，值和注释之间必须要有空格才行
    """
    v = v.split(" ;", 1)[0].split(" #", 1)[0]
    return re.sub(r"^[\s\u3000\xa0]+|[\s\u3000\xa0]+$", "", v)


def _load_cp():
    cp = configparser.RawConfigParser(
        strict=False,
        comment_prefixes=("#", ";"),
        inline_comment_prefixes=("#", ";")
    )
    cp.optionxform = str
    return cp


def _parse_include_globs(main_conf):
    """只给主配置，自动从它的 [include] 段解析子配置通配符。
    
    支持 supervisor 写法：值可含多个模式，用空格/换行/逗号分隔；
    相对路径按「相对主配置所在目录」展开成绝对路径。
    """
    if not main_conf or not os.path.isfile(main_conf):
        return []
    try:
        cp = _load_cp()
        cp.read(main_conf, encoding="utf-8-sig")
        if not cp.has_section("include"):
            return []
        raw = ""
        for key in ("files", "files_expand", "files_expanded"):
            if cp.has_option("include", key):
                raw = cp.get("include", key, fallback="") or ""
                break
        if not raw:
            sec_map = cp._sections.get("include", {})
            if isinstance(sec_map, dict):
                raw = sec_map.get("files", "") or ""
    except Exception:
        return []
    base_dir = os.path.dirname(os.path.abspath(main_conf))
    globs = []
    for part in re.split(r"[\s,]+", raw.strip()):
        part = _clean_value(part)
        if not part:
            continue
        if not os.path.isabs(part):
            part = os.path.join(base_dir, part)
        part = os.path.normpath(part)
        if part not in globs:
            globs.append(part)
    return globs


def _default_save_dir(globs):
    """新增段默认保存目录：取第一个子配置通配符所在目录。"""
    for g in globs or []:
        if "/" in g:
            return g.rsplit("/", 1)[0] + "/"
    return ""


def _default_save_ext(globs):
    """新增段默认后缀：跟随子配置通配符后缀（无通配符则用具体文件后缀）。"""
    for g in globs or []:
        base = g.rsplit("/", 1)[-1]
        if "*" in base:
            m = re.search(r"(\.[A-Za-z0-9]+)$", base)
            if m:
                return m.group(1)
    for g in globs or []:
        if "*" not in g:
            m = re.search(r"(\.[A-Za-z0-9]+)$", g)
            if m:
                return m.group(1)
    return ".conf"


def _get_all_configs():
    """加载所有配置，返回section_to_file映射和所有cp"""
    all_files = [MAIN_CONF] if os.path.isfile(MAIN_CONF) else []
    for pat in CONF_GLOBS:
        all_files += glob.glob(pat)
    all_files = list(dict.fromkeys(all_files))

    section_to_file = {}
    file_cps = {}
    for fpath in all_files:
        try:
            cp = _load_cp()
            cp.read(fpath, encoding="utf-8-sig")
            file_cps[fpath] = cp
            for sec in cp.sections():
                section_to_file[sec] = fpath
        except Exception:
            continue
    return section_to_file, file_cps, all_files


def _validate_config(content):
    """校验INI语法，返回(ok, msg)"""
    # 检查段头格式
    lines = content.splitlines()
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("["):
            if not stripped.endswith("]") or len(stripped) < 3:
                return False, f"第{i}行段头格式错误：缺少右括号或段名空"
            sec_name = stripped[1:-1].strip()
            if not sec_name:
                return False, f"第{i}行段名不能为空"
            # 检查段类型合法性
            valid_prefixes = ("program:", "eventlistener:", "group:", "fcgi-program:", "supervisord",
                              "unix_http_server", "inet_http_server", "supervisorctl", "rpcinterface:", "include")
            if not any(sec_name == p or sec_name.startswith(p) for p in valid_prefixes if not p.endswith(":")) and \
               not any(sec_name.startswith(p) for p in valid_prefixes if p.endswith(":")):
                return False, f"第{i}行未知段类型：[{sec_name}]"
    # 用configparser解析检查
    try:
        cp = _load_cp()
        cp.read_string(content)
    except Exception as e:
        return False, f"语法错误：{str(e)}"
    return True, "校验通过"


def _run_supervisorctl(args):
    """执行supervisorctl命令。自动加 -c 指向主配置，找不到就尝试几个常见绝对路径。"""
    
    base_candidates = ["supervisorctl"]
    # 主配置不是默认路径时，带上 -c 指定，避免连错其他 supervisord 实例
    if MAIN_CONF and MAIN_CONF != "/etc/supervisord.conf":
        args_with_c = ["-c", MAIN_CONF] + list(args)
    else:
        args_with_c = list(args)
    # PATH 里找不到时，尝试常见绝对路径
    if shutil.which("supervisorctl") is None:
        for p in ("/usr/bin/supervisorctl", "/usr/local/bin/supervisorctl",
                  "/usr/sbin/supervisorctl", "/bin/supervisorctl"):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                base_candidates = [p]
                break
    last_err = ""
    for base in base_candidates:
        cmd = [base] + args_with_c
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            out = (result.stdout or "") + (result.stderr or "")
            # supervisorctl status 对 STOPPED/EXITED 等非 RUNNING 进程也会返回非 0，
            # 但 stdout 里其实已经有完整的状态行，只要有输出就算成功
            if (result.stdout or "").strip():
                return True, result.stdout.strip()
            if result.returncode == 0:
                return True, out.strip()
            last_err = out.strip() or f"exit {result.returncode}"
        except FileNotFoundError:
            last_err = "supervisorctl: command not found"
            continue
        except Exception as e:
            last_err = str(e)
    return False, last_err


def _read_tail(path, lines):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return "".join(f.readlines()[-lines:])
    except Exception as e:
        return f"读取日志失败：{str(e)}"


def _find_group_of(prog_name, section_to_file, file_cps):
    """若 prog_name 属于某个 [group:x]（该段的 programs 里包含它），返回组名 x，否则返回 prog_name 自身。"""
    for sec in section_to_file:
        if not sec.startswith("group:"):
            continue
        try:
            cp = file_cps[section_to_file[sec]]
            raw = (cp.get(sec, "programs", fallback="") or "").replace("\n", ",")
        except Exception:
            continue
        names = [x.strip() for x in raw.split(",") if x.strip()]
        if prog_name in names:
            return sec.split(":", 1)[1]
    return prog_name


def _get_logs(stderr_logfile, stdout_logfile, lines=200):
    """获取进程日志：直接从配置定位日志文件，不依赖 supervisorctl status"""
    
    if not stderr_logfile and not stdout_logfile:
        return False, "该段未配置 stderr_logfile / stdout_logfile"
    
    res = {"stdout": "", "stderr": ""}
    exists_any = False
    missing = []
    
    if stderr_logfile:
        if os.path.exists(stderr_logfile):
            res["stderr"] = _read_tail(stderr_logfile, lines)
            exists_any = True
        else:
            missing.append(f"stderr={stderr_logfile}")
    
    if stdout_logfile:
        if os.path.exists(stdout_logfile):
            res["stdout"] = _read_tail(stdout_logfile, lines)
            exists_any = True
        else:
            missing.append(f"stdout={stdout_logfile}")
    
    if exists_any:
        # 文件存在但内容为空也是正常状态（例如刚被清空），不报错
        res["missing"] = missing
        return True, res
    
    return False, "日志文件不存在（" + ", ".join(missing) + "）"


def _clear_logs(stderr_logfile, stdout_logfile, stream="both"):
    """ 清空进程日志文件, stream 取 stdout / stderr / both """
    targets = []
    if stream in ("stdout", "both") and stdout_logfile:
        targets.append(("stdout", stdout_logfile))
    if stream in ("stderr", "both") and stderr_logfile:
        targets.append(("stderr", stderr_logfile))
    if not targets:
        return False, "该段未配置对应的日志文件"
    cleared = []
    for std, logfile in targets:
        try:
            if os.path.exists(logfile):
                # 直接截断为 0 字节；supervisor 以追加方式写，后续日志会继续写入
                with open(logfile, "wb"):
                    pass
                cleared.append(logfile)
            else:
                cleared.append(logfile + f"（{std}文件不存在）")
        
        except Exception as e:
            return False, f"{std}清空失败：{str(e)}"
    
    return True, "已清空日志：" + "，".join(cleared)


class ConfigAgentHandler(BaseHTTPRequestHandler):
    def _send_json(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def do_OPTIONS(self):
        self._send_json({})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        
        # 节点信息
        if path == "/api/node_info":
            ok, out = _run_supervisorctl(["version"])
            self._send_json({
                "ok": True,
                "version": out if ok else "unknown",
                "main_conf": MAIN_CONF,
                "conf_globs": CONF_GLOBS,
                "conf_globs_source": CONF_GLOBS_SOURCE,
                "save_dir": _default_save_dir(CONF_GLOBS),
                "save_ext": _default_save_ext(CONF_GLOBS)
            })
            return
        
        
        # 配置段列表
        if path == "/api/sections":
            section_to_file, file_cps, all_files = _get_all_configs()
            sections = []
            for sec, fpath in section_to_file.items():
                # 段类型
                if sec.startswith("program:"):
                    sec_type = "进程"
                    sec_name = sec[8:]
                elif sec.startswith("eventlistener:"):
                    sec_type = "监听器"
                    sec_name = sec[14:]
                elif sec.startswith("fcgi-program:"):
                    sec_type = "FastCGI"
                    sec_name = sec[13:]
                elif sec.startswith("group:"):
                    sec_type = "分组"
                    sec_name = sec[6:]
                else:
                    sec_type = "其他"
                    sec_name = sec
                sections.append({
                    "name": sec,
                    "short_name": sec_name,
                    "type": sec_type,
                    "file": fpath
                })
            self._send_json({"ok": True, "sections": sections})
            return
        
        
        # 获取段配置（表单模式）
        if path == "/api/section_options":
            sec = qs.get("section", [""])[0]
            fpath = qs.get("file", [""])[0]
            if not sec or not fpath or not os.path.exists(fpath):
                self._send_json({"ok": False, "msg": "参数错误或文件不存在"}, 400)
                return
            try:
                cp = _load_cp()
                cp.read(fpath, encoding="utf-8-sig")
                if not cp.has_section(sec):
                    self._send_json({"ok": False, "msg": "段不存在"}, 404)
                    return
                opts = {}
                for k, v in cp._sections[sec].items():
                    if k == "__name__":
                        continue
                    opts[_clean_value(k)] = _clean_value(v)
                self._send_json({"ok": True, "options": opts})
            except Exception as e:
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        
        # 获取段配置文本（文本模式）
        if path == "/api/section_text":
            fpath = qs.get("file", [""])[0]
            if not fpath or not os.path.exists(fpath):
                self._send_json({"ok": False, "msg": "文件不存在"}, 400)
                return
            try:
                with open(fpath, "r", encoding="utf-8-sig") as f:
                    content = f.read()
                self._send_json({"ok": True, "content": content, "file": fpath})
            except Exception as e:
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        
        # 获取进程列表
        if path == "/api/processes":
            procs = []
            procs = sup.get_all_processes()
            self._send_json({"ok": True, "processes": procs})
            return
        
        
        # 文件是否存在（前端防重名用）
        if path == "/api/file_exists":
            fpath = qs.get("file", [""])[0]
            self._send_json({"ok": True, "exists": bool(fpath) and os.path.exists(fpath)})
            return
        
        
        # 获取进程日志
        if path == "/api/logs":
            stderr_logfile = qs.get("stderr_logfile", [""])[0]
            stdout_logfile = qs.get("stdout_logfile", [""])[0]
            lines = int(qs.get("lines", ["200"])[0])
            if not stderr_logfile and not stdout_logfile:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            ok, res = _get_logs(stderr_logfile, stdout_logfile, lines)
            if ok:
                self._send_json({"ok": True, **res})
            else:
                self._send_json({"ok": False, "msg": res}, 500)
            return
        
        
        self._send_json({"ok": False, "msg": "GET 接口不存在"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len).decode("utf-8")
        
        try:
            data = json.loads(body) if body else {}
        except:
            data = {}
        
        # 保存段配置（表单模式）
        if path == "/api/save_section":
            sec = data.get("section")
            fpath = data.get("file")
            options = data.get("options", {})
            if not sec or not fpath:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            try:
                # 先备份
                if os.path.exists(fpath):
                    os.replace(fpath, fpath + ".bak")
                cp = _load_cp()
                if os.path.exists(fpath + ".bak"):
                    cp.read(fpath + ".bak", encoding="utf-8-sig")
                if not cp.has_section(sec):
                    cp.add_section(sec)
                # 删旧键
                existing = []
                if sec in cp._sections:
                    existing = [k for k in cp._sections[sec].keys() if k != "__name__"]
                for k in existing:
                    if _clean_value(k) not in options:
                        cp.remove_option(sec, k)
                # 加新键
                for k, v in options.items():
                    cp.set(sec, k, str(v))
                #在内存中创建一个“虚拟文件”，并将数据写入这个内存缓冲区，而不是写入硬盘上的真实文件。
                buf = io.StringIO()
                cp.write(buf)
                ok, msg = _validate_config(buf.getvalue())
                if not ok:
                    # 校验失败恢复备份
                    if os.path.exists(fpath + ".bak"):
                        os.replace(fpath + ".bak", fpath)
                    self._send_json({"ok": False, "msg": f"校验失败：{msg}"}, 400)
                    return
                _atomic_write(fpath, buf.getvalue())
                # 删备份
                if os.path.exists(fpath + ".bak"):
                    os.unlink(fpath + ".bak")
                self._send_json({"ok": True, "msg": "保存成功"})
            except Exception as e:
                if os.path.exists(fpath + ".bak"):
                    os.replace(fpath + ".bak", fpath)
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        # 保存文本模式
        if path == "/api/save_text":
            fpath = data.get("file")
            content = data.get("content", "")
            if not fpath:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            try:
                ok, msg = _validate_config(content)
                if not ok:
                    self._send_json({"ok": False, "msg": f"校验失败：{msg}"}, 400)
                    return
                if os.path.exists(fpath):
                    os.replace(fpath, fpath + ".bak")
                _atomic_write(fpath, content)
                if os.path.exists(fpath + ".bak"):
                    os.unlink(fpath + ".bak")
                self._send_json({"ok": True, "msg": "保存成功"})
            except Exception as e:
                if os.path.exists(fpath + ".bak"):
                    os.replace(fpath + ".bak", fpath)
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        # 新增段
        if path == "/api/add_section":
            sec = data.get("section")
            fpath = data.get("target_file")
            options = data.get("options", {})
            if not sec or not fpath:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            try:
                # 检查段是否已存在
                section_to_file, _, _ = _get_all_configs()
                if sec in section_to_file:
                    self._send_json({"ok": False, "msg": f"段[{sec}]已存在"}, 400)
                    return
                cp = _load_cp()
                if os.path.exists(fpath):
                    os.replace(fpath, fpath + ".bak")
                    cp.read(fpath + ".bak", encoding="utf-8-sig")
                cp.add_section(sec)
                for k, v in options.items():
                    cp.set(sec, k, str(v))
                #在内存中创建一个“虚拟文件”，并将数据写入这个内存缓冲区，而不是写入硬盘上的真实文件。
                buf = io.StringIO()
                cp.write(buf)
                ok, msg = _validate_config(buf.getvalue())
                if not ok:
                    if os.path.exists(fpath + ".bak"):
                        os.replace(fpath + ".bak", fpath)
                    self._send_json({"ok": False, "msg": f"校验失败：{msg}"}, 400)
                    return
                _atomic_write(fpath, buf.getvalue())
                if os.path.exists(fpath + ".bak"):
                    os.unlink(fpath + ".bak")
                self._send_json({"ok": True, "msg": f"新增段[{sec}]成功，写入{os.path.basename(fpath)}", "file": fpath})
            except Exception as e:
                if os.path.exists(fpath + ".bak"):
                    os.replace(fpath + ".bak", fpath)
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        # 删除段
        if path == "/api/delete_section":
            sec = data.get("section")
            fpath = data.get("file")
            if not sec or not fpath:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            try:
                
                # 检查段类型合法性
                valid_prefixes = ("supervisord", "unix_http_server", "inet_http_server", "supervisorctl", "rpcinterface:", "include")
                if sec in valid_prefixes or sec.startswith(valid_prefixes):
                    self._send_json({"ok": False, "msg": "此段名禁止删除"}, 400)
                    return
                
                if os.path.exists(fpath):
                    os.replace(fpath, fpath + ".bak")
                cp = _load_cp()
                cp.read(fpath + ".bak", encoding="utf-8-sig")
                if not cp.has_section(sec):
                    os.replace(fpath + ".bak", fpath)
                    self._send_json({"ok": False, "msg": "段不存在"}, 404)
                    return
                # 删除段
                cp.remove_section(sec)
                #在内存中创建一个“虚拟文件”，并将数据写入这个内存缓冲区，而不是写入硬盘上的真实文件。
                buf = io.StringIO()
                cp.write(buf)
                _atomic_write(fpath, buf.getvalue())
                if os.path.exists(fpath + ".bak"):
                    os.unlink(fpath + ".bak")
                self._send_json({"ok": True, "msg": f"删除段[{sec}]成功"})
            except Exception as e:
                if os.path.exists(fpath + ".bak"):
                    os.replace(fpath + ".bak", fpath)
                self._send_json({"ok": False, "msg": str(e)}, 500)
            return
        
        
        # 清空日志
        if path == "/api/clear_logs":
            stderr_logfile = data.get("stderr_logfile")
            stdout_logfile = data.get("stdout_logfile")
            stream = (data.get("stream") or "both").lower()
            if stream not in ("stdout", "stderr", "both"):
                stream = "both"
            if not stderr_logfile and not stdout_logfile:
                self._send_json({"ok": False, "msg": "参数错误"}, 400)
                return
            ok, msg = _clear_logs(stderr_logfile, stdout_logfile, stream)
            self._send_json({"ok": ok, "msg": msg}, 200 if ok else 500)
            return
        
        
        # 重载配置：先 reread 让 supervisor 发现配置变化，再 update 应用变更
        if path == "/api/reload":
            ok1, msg1 = _run_supervisorctl(["reread"])
            ok2, msg2 = _run_supervisorctl(["update"])
            ok = ok1 and ok2
            msg = (msg1 or "") + (("\n" + msg2) if msg1 and msg2 else (msg2 or ""))
            self._send_json({"ok": ok, "msg": msg or "已重载"})
            return
        
        self._send_json({"ok": False, "msg": "POST 接口不存在"}, 404)
    '''
    def log_message(self, format, *args):
        # 关闭默认日志输出
        return
    '''

def main():
    global MAIN_CONF, CONF_GLOBS, CONF_GLOBS_SOURCE
    parser = argparse.ArgumentParser(description="Supervisor配置管理Agent")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=9529, help="监听端口")
    parser.add_argument("--main-conf", default=MAIN_CONF, help="supervisor主配置路径")
    parser.add_argument("--conf-globs", nargs="+", default=None,
                        help="子配置通配符（不传则自动从主配置 [include] 段解析）")
    args = parser.parse_args()
    
    MAIN_CONF = args.main_conf
    # 子配置来源优先级：命令行显式指定 > 主配置 [include] 解析 > 兜底默认
    if args.conf_globs:
        CONF_GLOBS = args.conf_globs
        CONF_GLOBS_SOURCE = "cli"
    else:
        auto_globs = _parse_include_globs(MAIN_CONF)
        if auto_globs:
            CONF_GLOBS = auto_globs
            CONF_GLOBS_SOURCE = "include"
        else:
            CONF_GLOBS_SOURCE = "default"
    
    server = HTTPServer((args.host, args.port), ConfigAgentHandler)
    logger.info(f"Supervisor配置Agent启动，监听 {args.host}:{args.port}")
    logger.info(f"主配置: {MAIN_CONF}")
    if CONF_GLOBS_SOURCE == "include":
        logger.info(f"子配置（自动解析自主配置 [include] 段）: {CONF_GLOBS}")
    elif CONF_GLOBS_SOURCE == "cli":
        logger.info(f"子配置（命令行指定）: {CONF_GLOBS}")
    else:
        logger.warning(f"子配置（主配置无 [include]，使用兜底默认）: {CONF_GLOBS}")
    logger.info(f"新增段默认目录: {_default_save_dir(CONF_GLOBS) or '-'}  默认后缀: {_default_save_ext(CONF_GLOBS)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.warning("\n停止服务")
        server.server_close()


if __name__ == "__main__":
    main()
