#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Supervisor Event Listener + WebSocket 广播 (含指令控制版 + 抖动循环检测 + 手动确认)
- 监听所有进程状态变化，实时推送给前端网页
- 响应前端发来的启停/重启/日志拉取/确认抖动指令
- 每 10 秒节点全局校准一次，解决重启瞬间丢事件、状态卡 STOPPING 的问题
- 抖动循环检测：2 分钟内抖动 ≥ 3 次标记为抖动，稳定 2 分钟后自动解除
- 管理员可手动点「确认已处理」立即清除警告

什么是抖动？
如果一个进程 STARTING -> RUNNING -> STARTING 状态一直循环，我把此进程状态定义为抖动

适配 websockets >= 12（新版 handler 只接收一个 websocket 参数）
"""
import sys, os, time, json, socket, glob
import asyncio
import threading
import logging
from collections import defaultdict
from xmlrpc.client import ServerProxy, Fault
from supervisor.xmlrpc import SupervisorTransport
import websockets
import traceback
import argparse
import random
import configparser
from supervisor.options import UnhosedConfigParser

# --- 日志（输出到 stderr，避免污染 stdout 的事件协议） ---
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    stream=sys.stderr
)
logger = logging.getLogger("listener")

#fork子进程时的日志文件
SELF_LOG_FILE = "/tmp/listener-self.log"


# --- 外部参数：全部由 supervisord 的 command = python3 this.py --ws-host 9527 传参 ---
def parseArgs():
    ap = argparse.ArgumentParser(description="Supervisor 事件监听 + WS 广播")
    ap.add_argument("--host", default="0.0.0.0", help="WebSocket 监听地址")
    ap.add_argument("--port", type=int, default=9527, help="WebSocket 监听端口")
    ap.add_argument("--target", default="/tmp/supervisor.sock",
                   help="socket /tmp/supervisor.sock, URL http://用户:密码@localhost:端口/RPC2")
    ap.add_argument("--user", default=None, help="socket 用户名（服务端没设凭据则不传）")
    ap.add_argument("--passwd", default=None, help="socket 密码（服务端没设凭据则不传）")
    ap.add_argument("--exclude", default=None, help="要排除的进程或监听器，多个用逗号分隔")
    return ap.parse_args()


# --- 获取配置文件的配置项数据 ---
def get_configuration_data(main_conf="/etc/supervisor/supervisord.conf"):
    """
    解析 ini 规范的配置文件
    返回结构:
    {
      "unix_http_server": {"file": "/tmp/supervisor.sock", "chmod": "0700"},
      "program:xxx":      {"command": "...", "autostart": "true", ...},
      "eventlistener:yyy":{"command": "...", "events": "PROCESS_STATE", ...},
      "inet_http_server": {"port": "0.0.0.0:8000","username': "admin","password": "admin"},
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
    # logger.info(f'获取到段名的配置项的值：{cp.get("include", "files")}')#/abc/*.ini /aaa/xxx.conf
    # logger.info(f'获取到段名的配置项的值：{cp.get("unix_http_server", "file")}')#/tmp/supervisor.sock
    
    ''''''
    # 2、files=/abc/*.ini   /aaa/xxx.conf，不管中间有多少个空格，自动合并作为一个分隔符
    # fallback="" 表示读取不到时的默认值
    include_files = cp.get("include", "files", fallback="").split() # ['/abc/*.ini', '/aaa/xxx.conf']
    logger.info(f'include段名files配置项：{include_files}')
    
    if include_files:
        # 3、在“具体路径”和“通配符路径”中，过滤掉不合法的文件，得到"真实存在"的一份路径列表
        new_list=[f for g in include_files for f in glob.glob(g)]
        logger.info(f'新追加的列表：{new_list}')
        
        # （可选）去重，重复也没有关系 cp.read() 可以自动处理
        new_list = list(dict.fromkeys(new_list))
        logger.info(f'去重后的列表：{new_list}')
    else:
        new_list=[]
    
    # 4、第二次追加读取
    cp.read(new_list)
    
    all_sections = cp.sections()#['unix_http_server', 'supervisord', 'program:xxx', 'group:yyy', 'eventlistener:zzz', ...]
    
    #监听器名称集合
    eventlistener_set = {s.split(":", 1)[1] for s in all_sections if s.startswith("eventlistener:")}
    
    #普通进程名称集合（不带组名的进程名称）
    program_set = {s.split(":", 1)[1] for s in all_sections if s.startswith("program:")}
    
    # 5、 组装结果
    result = {}
    for sec in all_sections:
        opts = {}
        for k, v in cp.items(sec):
            opts[k] = v
        result[sec] = opts
    
    # 加入 监听器名称集合 与 普通进程名称集合（不带组名的进程名称）
    result["eventlistener"] = eventlistener_set
    result["program"] = program_set
    
    return result


conf_data = get_configuration_data()

EVENTLISTENER = conf_data.get("eventlistener")#监听器名称集合
PROGRAM       = conf_data.get("program")#普通进程名称集合（不带组名的进程名称）
SOCK_FILE     = conf_data.get("unix_http_server").get("file")#socket文件地址

logger.info(f"监听器集合：{EVENTLISTENER}")


argsThis = parseArgs()

# ---------- websockets 广播连接配置 ----------
WS_CLIENTS = set()
WS_HOST    = argsThis.host
WS_PORT    = argsThis.port

# ---------- RPC 本地socket连接配置 ----------
RPC_TARGET = SOCK_FILE or argsThis.target # 支持 /tmp/supervisor.sock 和 http://用户:密码@localhost:端口/RPC2
RPC_USER   = conf_data.get("unix_http_server").get("username") or argsThis.user
RPC_PASSWD = conf_data.get("unix_http_server").get("password") or argsThis.passwd

# ---------- 进程抖动检测 及全局校准配置 ----------
CRASH_WINDOW_SECONDS = 60 # 时间窗口，秒
CRASH_THRESHOLD      = 3  # 时间窗口内抖动次数达到该值，进程状态标记为抖动
CALIBRATION_INTERVAL = random.randint(10, 30) # 节点校准时间间隔，秒（这里取10-30的随机整数）

# ---------- 检测到进程抖动处理方式 配置 ----------
KEEP_FLAP_MARK = True # 是否保持抖动标记（True 不自动清除标记，手动确认处理后再清除标记）
AUTO_STOPPED = True # 是否允许抖动进程自动停止, True 自动停止

# ---------- 本监听器的变量 配置 ----------
MAIN_LOOP = None
CRASH_STATE_LOCK = threading.Lock()
RESTART_TIMESTAMPS = defaultdict(list) # { full_name: [最近启动的时间戳列表] }
ACKNOWLEDGED_CRASHES = {} # { full_name: 被管理员手动确认过的时间戳 }
EVER_RUNNING = set() # 曾经成功进入过 RUNNING 的进程集合，用于区分「起不来」和「能起来但反复挂」


################ 监听程序主体 ################

def detect_crash_loop(full_name):
    """
    滑动窗口检测：
    - 记录该进程每次进入 STARTING 的时间戳
    - 时间戳条数如果达到阈值 CRASH_THRESHOLD 并且抖动未被确认处理，is_flapping=True
    - KEEP_FLAP_MARK=False 清理超出窗口时间 CRASH_WINDOW_SECONDS 的旧时间戳
    - 如果被管理员确认过，且确认后未出现新的抖动，则返回 is_flapping=False
    返回 (is_flapping, count, last_start, acknowledged)
    """
    now = time.time()
    with CRASH_STATE_LOCK:
        timestamps = RESTART_TIMESTAMPS[full_name]
        
        #如果不保持抖动标记，则不断清除窗口时间以外的记录，这样抖动记数会一直减少
        #达不到抖动阈值时，抖动标记就会清除
        if not KEEP_FLAP_MARK:
            
            # 清理窗口外的记录
            cutoff = now - CRASH_WINDOW_SECONDS
            while timestamps and timestamps[0] < cutoff:
                timestamps.pop(0)
            
        count = len(timestamps)
        last_start = timestamps[-1] if timestamps else 0
        
        # 检查是否被手动确认过
        ack_ts = ACKNOWLEDGED_CRASHES.get(full_name, 0)
        # 如果最后一次重启发生在确认之后，说明确认后又崩了，确认失效
        acknowledged = ack_ts > 0 and last_start <= ack_ts
        
        is_flapping = count >= CRASH_THRESHOLD and not acknowledged
        
        return is_flapping, count, last_start, acknowledged


def record_restart(full_name, from_state=None):
    """
    进程进入 STARTING 时调用，记录一次启动时间戳。
    
    仅当满足「真频繁抖动」语义时才计数：
    1. 该进程**曾经成功进入过 RUNNING**（即真正跑起来过）
       —— 从未跑起来、反复 BACKOFF/FATAL 的进程不归抖动，归入「失败进程」
    2. 这次 STARTING 是**从 EXITED 自动拉起**（运行中异常退出，被 Supervisor 拉起来）
       —— 从 STOPPED 启动属于管理员手动操作，不计数
       —— 从 BACKOFF 启动属于启动失败重试，进程根本没跑起来，不计抖动（归失败进程）
    返回是否真正计了一次抖动。
    """
    with CRASH_STATE_LOCK:
        # 条件1：从未进入 RUNNING → 根本没跑起来过，属于启动失败（失败进程），不计抖动
        if full_name not in EVER_RUNNING:
            return False
        # 条件2：从 STOPPED 启动 → 管理员手动 start/restart，不计抖动
        if from_state == "STOPPED":
            return False
        # 条件3：从 BACKOFF 启动 → 启动失败重试，进程没跑起来，属于失败进程，不计抖动
        if from_state == "BACKOFF":
            return False
        # 条件4：从 EXITED（运行中异常退出）→ 真抖动，计数
        if from_state == "EXITED":
            RESTART_TIMESTAMPS[full_name].append(time.time())
            return True
        # 其他 from_state 不计数
        return False


def mark_running(full_name):
    """进程成功进入 RUNNING 时调用：标记该进程「能跑起来」，并清理窗口外旧抖动记录。"""
    now = time.time()
    with CRASH_STATE_LOCK:
        EVER_RUNNING.add(full_name)
        # 清理 CRASH_WINDOW_SECONDS 秒以前的旧抖动记录，稳定运行后标记会自动消失
        cutoff = now - CRASH_WINDOW_SECONDS
        timestamps = RESTART_TIMESTAMPS[full_name]
        while timestamps and timestamps[0] < cutoff:
            timestamps.pop(0)


def acknowledge_crash(full_name):
    """管理员手动确认已处理该抖动，立即清除警告"""
    with CRASH_STATE_LOCK:
        ACKNOWLEDGED_CRASHES[full_name] = time.time()
        # 同时清空该进程的重启记录，这样即使再次抖动也会重新计数
        RESTART_TIMESTAMPS[full_name].clear()
        
    return {"success": True, "message": "已确认处理"}


# ================= Supervisor 配置文件解析器 =================

class SupervisorConfigParser:
    
    def __init__(self, main_conf="/etc/supervisor/supervisord.conf"):
        self.main_conf  = main_conf
    
    
    def get_all_conf_file_list(self):
        """
        解析 ini 规范的配置文件
        获取所有的配置文件路径
        """
        cp = configparser.RawConfigParser(
            strict=False,# False 表示让解析器容忍"重复项"，不报错
            comment_prefixes=("#", ";"),       # 行首注释（默认就有）
            inline_comment_prefixes=("#", ";") # 行内#/;后面的内容自动识别为注释
        )
        
        # 1、第一次先读取主配置文件，先检测有没有[include]段名
        cp.read([self.main_conf])
        
        # 2、files=/abc/*.ini   /aaa/xxx.conf，不管中间有多少个空格，自动合并作为一个分隔符
        # fallback="" 表示读取不到时的默认值
        # ['/abc/*.ini', '/aaa/xxx.conf']
        include_files = cp.get("include", "files", fallback="").split()
        
        if include_files:
            # 3、在“具体路径”和“通配符路径”中，过滤掉不合法的文件，得到"真实存在"的一份路径列表
            all_conf_file_list=[f for g in include_files for f in glob.glob(g)] + [self.main_conf]
            # （可选）去重，重复也没有关系 cp.read() 可以自动处理
            all_conf_file_list = list(dict.fromkeys(all_conf_file_list))
        else:
            all_conf_file_list=[self.main_conf]
        
        return all_conf_file_list
    
    
    def read_config_file(self, conf_files):
        '''
        这里使用 UnhosedConfigParser 是因为要使用 section_to_file
        它可以输出段名所在的配置文件路径，方便有指对性的修改某一个配置文件
        而不影响其它的文件
        '''
        cp = UnhosedConfigParser()
        cp.read(conf_files)
        return cp
    
    
    def add_section(self, conf_file_path, dictionary):
        '''
        新增段名，已经存在的段不作处理，只新增，不修改
        只有段名，但是没有配置项，也就是没有键值对，则跳过
        注意：进程段名和监听器段名，必须要有 "command" 不然不运行，这个此函数没有进行判断
        conf_file_path  要修改或要创建的配置文件
        dictionary 字典形式的配置数据
        {
          "program:xxx_test300": {"command": "tail -f /dev/null", "autostart": "true"},
          "program:xxx_test101": {"command": "tail -f /dev/null", "autostart": "true"},
          "program:xxx_test102": {},
        }
        '''
        
        out = self.read_config_file(conf_file_path)
        
        all_conf_file_list = self.get_all_conf_file_list() #获取所有的配置文件路径
        cp = self.read_config_file(all_conf_file_list)     #加载所有配置文件
        
        #获取所有段名
        all_sections = cp.sections()
        for section, obj in dictionary.items():
            #段名存在时直接跳过，不处理；配置项为空时，也跳过
            if section not in all_sections and obj:
                #新增段名
                out.add_section(section)
                for k, v in obj.items():
                    #新增段名的配置项
                    out.set(section, k, v)
        
        #生成配置文件（直接覆盖）
        with open(conf_file_path, "w", encoding="utf-8") as f:
            out.write(f)
    
    
    def set_option(self, dictionary):
        '''
        改已存在的键 / 新增键
        {
          "program:xxx_test300": {"autostart": "false", "startretries":"1"},
          "program:xxx_test101": {"autostart": "true", "startretries":"2"},
          "program:xxx_test102": {},
        }
        '''
        
        all_conf_file_list = self.get_all_conf_file_list() #获取所有的配置文件路径
        cp = self.read_config_file(all_conf_file_list)     #加载所有配置文件
        
        #获取所有段名
        all_sections = cp.sections()
        for section, obj in dictionary.items():
            #段名存在并且配置项不为空时
            if section in all_sections and obj:
                #获取段名所在的配置文件路径
                target_conf_file = cp.section_to_file.get(section)
                #加载指定的配置文件
                cp_target = self.read_config_file(target_conf_file)
                for k, v in obj.items():
                    # 只打开这一个文件改，别的文件不动
                    cp_target.set(section,k,v)
                
                with open(target_conf_file, "w", encoding="utf-8") as f:
                    cp_target.write(f)


    def remove_section(self, dictionary):
        '''
        删段
        整段连同配置一起删
        {
          "program:xxx_test300",
          "program:xxx_test101",
          "program:xxx_test102",
        }
        '''
        all_conf_file_list = self.get_all_conf_file_list() #获取所有的配置文件路径
        cp = self.read_config_file(all_conf_file_list)     #加载所有配置文件
        
        #获取所有段名
        all_sections = cp.sections()
        for section in dictionary:
            if section in all_sections:
                target_conf_file = cp.section_to_file.get(section)
                cp_target = self.read_config_file(target_conf_file)
                # 只打开这一个文件改，别的文件不动
                cp_target.remove_section(section)
                
                with open(target_conf_file, "w", encoding="utf-8") as f:
                    cp_target.write(f)
    
    
    def remove_option(self, dictionary):
        '''
        删键
        键不存在默认不报错，返回 None
        注意：如果所有键都被删除，就会只剩下一个段名，运行会报错，此函数没有兜底，慎用
        {
          "program:xxx_test300": {"command", "autostart"},
          "program:xxx_test101": {"command", "autostart"},
          "program:xxx_test102": {},
        }
        '''
        
        all_conf_file_list = self.get_all_conf_file_list() #获取所有的配置文件路径
        cp = self.read_config_file(all_conf_file_list)     #加载所有配置文件
        
        #获取所有段名
        all_sections = cp.sections()
        for section, obj in dictionary.items():
            #段名存在并且配置项不为空时
            if section in all_sections and obj:
                #获取段名所在的配置文件路径
                target_conf_file = cp.section_to_file.get(section)
                #加载指定的配置文件
                cp_target = self.read_config_file(target_conf_file)
                for k in obj:
                    # 只打开这一个文件改，别的文件不动
                    cp_target.remove_option(section, k)
                
                with open(target_conf_file, "w", encoding="utf-8") as f:
                    cp_target.write(f)


'''
scp = SupervisorConfigParser(main_conf="/etc/supervisor/supervisord.conf")

abc = {
      "program:xxx_test300": {"command": "tail -f /dev/null", "autostart": "true"},
      # "program:xxx_test101": {"command": "tail -f /dev/null", "autostart": "true"},
      "program:xxx_test102": {},
    }

scp.add_section("/etc/supervisor/conf.d/diy.ini", abc)
'''

# ================= Supervisor XML-RPC 操作封装 =================

class SupervisorProxy:
    
    def __init__(self, target, username=None, password=None):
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
            logger.warning(f"{func} RPC调用失败，尝试重连: {e}")
            self._connect()
            return func(*args, **kwargs)
    
    
    def get_all_processes(self):
        """获取所有进程完整信息
        在原始数据中，追加了抖动循环检测数据
        """
        try:
            procs = self._retry(self.rpc.supervisor.getAllProcessInfo)
            result = []
            for p in procs:
                full_name = f"{p['group']}:{p['name']}" if p["group"] != p["name"] else p["name"]
                # 当前处于 RUNNING 的进程标记为「能跑起来」，
                # 这样即使 listener 自身重启，也能在下次全量校准时重建 EVER_RUNNING
                if p["statename"] == "RUNNING":
                    mark_running(full_name)#标记进程进入 RUNNING 状态
                is_flapping, flap_count, last_start, acknowledged = detect_crash_loop(full_name)
                result.append({
                    "name": p["name"],
                    "group": p["group"],
                    "full_name": full_name,
                    "start": p["start"],
                    "stop": p["stop"],
                    "state": p["state"], #状态数字编号
                    "statename": p["statename"], #状态名称
                    "pid": p["pid"],
                    "description": p.get("description", ""),
                    "exitstatus": p.get("exitstatus", 0),
                    "flapping": is_flapping,
                    "flap_count": flap_count,
                    "last_restart_ts": last_start,
                    "acknowledged": acknowledged,
                    "sync_interval": CALIBRATION_INTERVAL, #此监听器的同步间隔，秒
                    "eventlistener": 1 if p["name"] in EVENTLISTENER else 0, #判断进程种类
                })
            return result
        except Exception as e:
            logger.error(f"getAllProcessInfo 失败: {e}")
            return []
    
    def start_process(self, full_name):
        """启动进程，full_name 形如 'group:name' 或 'name'"""
        try:
            self._retry(self.rpc.supervisor.startProcess, full_name, True)
            return {"success": True}
        except Fault as e:
            return {"success": False, "error": e.faultString}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    def stop_process(self, full_name):
        """停止进程，full_name 形如 'group:name' 或 'name'"""
        try:
            self._retry(self.rpc.supervisor.stopProcess, full_name, True)
            return {"success": True}
        except Fault as e:
            return {"success": False, "error": e.faultString}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    
    def startAll(self):
        """启动全部进程"""
        try:
            self._retry(self.rpc.supervisor.startAllProcesses)
            return {"success": True}
        except Fault as e:
            return {"success": False, "error": e.faultString}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    def stopAll(self):
        """停止全部进程
        但是会把本监听器也给停止了，所以此方法前端已经删掉了
        """
        try:
            self._retry(self.rpc.supervisor.stopAllProcesses)
            return {"success": True}
        except Fault as e:
            return {"success": False, "error": e.faultString}
        except Exception as e:
            return {"success": False, "error": str(e)}
    
    
    def restart_process(self, full_name):
        """重启进程，full_name 形如 'group:name' 或 'name'"""
        # 先判断目标是不是本监听器自己——是自己就不能在本进程里直接 stop，
        # 否则 stop 后本进程立刻死亡，后面的 start 永远执行不到
        
        # 认出「本监听器自己」的组名。
        # 首选 --exclude 直接传进来的名字（配置传参 --exclude %(program_name)s，
        # supervisor 会自动展开成 [eventlistener:xxx] 的 xxx，不用手写也不会写错），
        # 没传该参数时才退回 supervisord 注入的环境变量（向后兼容），
        # SUPERVISOR_GROUP_NAME == SUPERVISOR_PROCESS_NAME == %(program_name)s，
        # 因为监听器不能自定义分组，所以监听的组名与进程名是一样的
        exclude_names = set()
        if argsThis.exclude:#排除的进程或监听器
            for _n in argsThis.exclude.split(","):
                _n = _n.strip()
                if _n:
                    exclude_names.add(_n)
        else:
            _g = os.environ.get("SUPERVISOR_GROUP_NAME")#本监听器的组名
            if _g:
                exclude_names.add(_g)
        
        # 因为监听器不能自定义分组，所以监听的组名与进程名是一样的
        # 取出目标的组名（full_name 可能是 'group:name' 或只有 'name'）
        target_group = full_name.split(":")[0] if ":" in full_name else full_name
        
        if target_group in exclude_names:
            # 重启目标就是自己，交给 fork 出来的临时子进程处理
            logger.info("🧩 接收到重启本监听器的指令，交由临时子进程执行")
            return self._self_update_via_child([], [target_group], [])
        
        ''''''
        # 目标是其他进程，走以下重启逻辑
        calls = [
            {'methodName':'supervisor.stopProcess', 'params': [full_name]},
            {'methodName':'supervisor.startProcess', 'params': [full_name]},
        ]
        try:
            self.rpc.system.multicall(calls)
            return {"success": True}
        except Fault as e:
            return {"success": False, "error": e.faultString}
        except Exception as e:
            return {"success": False, "error": str(e)}
        
        '''
        # 目标是其他进程，走以下重启逻辑
        stop_res = self.stop_process(full_name)
        if not stop_res["success"]:
            # 如果进程本来就是停的，stop 会报错，不影响直接 start
            if "NOT_RUNNING" not in stop_res.get("error", ""):
                return stop_res
        time.sleep(0.5)
        return self.start_process(full_name)
        '''
    
    def _self_update_via_child(self, added, changed, removed):
        """本监听器自身配置发生变化时的自更新。
        
        在本进程里直接 stop 自己，会让后面的 remove/add 永远执行不到，
        所以 fork 一个临时子进程：父进程照常收尾并返回，子进程等本进程
        退出后再按「先删→再改→再加」的顺序完成全部变更（含自己的新名字），
        执行完立即退出（不常驻、不占端口）。
        
        added / changed / removed：原样接收 supervisor.reloadConfig 返回
        的三个列表，由子进程按父进程原本的顺序完整处理，避免父进程抢先
        add 改名后的新组导致端口冲突、新进程起不来。
        """
        try:
            pid = os.fork()
        except OSError as e:
            logger.error(f"❌ 无法派生子进程完成自身重载: {e}")
            return False
        
        if pid > 0:
            # 父进程：立即返回，让本次 reloadConfig 的结果照常回给前端；
            # 自身会在子进程 stopProcessGroup 时被 SIGTERM 结束，端口随之释放
            logger.info(f"🧩 已派生临时进程(pid={pid})，稍后由它完成全部配置应用")
            return True
        
        # ================= 以下只在子进程中执行 =================
        # fork 后子进程只剩当前线程，这里只做 sleep + RPC + 写 fd，
        # 不使用 logger（避免继承到其他线程持有的锁而卡死）
        def _log(msg):
            try:
                _ts = time.strftime("%Y-%m-%d %H:%M:%S")
                _line = f"{_ts} {msg}\n"
                _lf = os.open(SELF_LOG_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                try:
                    os.write(_lf, _line.encode("utf-8", "replace"))
                finally:
                    os.close(_lf)
            except Exception:
                pass
        
        def _stop_and_remove(rpc, group):
            try:
                rpc.supervisor.stopProcessGroup(group, True)
                _log(f"[info] 已停止 {group}")
            except Exception as e:
                _log(f"[error] stop {group}: {e}")   # 本进程可能已退出，可忽略
            try:
                rpc.supervisor.removeProcessGroup(group)
                _log(f"[info] 已移除 {group}")
            except Exception as e:
                _log(f"[error] remove {group} 失败: {e}")
        
        try:
            os.setsid()  # 脱离原进程组，避免 killasgroup 时被一起杀掉
            _devnull = os.open(os.devnull, os.O_RDWR)
            os.dup2(_devnull, 0)
            os.dup2(_devnull, 1)
            os.dup2(_devnull, 2)
            try:
                os.close(_devnull)
            except OSError:
                pass
            
            # 等一会儿，让父进程把本次结果送给前端，避免前端收不到响应
            # 本监听器自身配置发生变化（改 command、参数、环境变量等）或重启时，
            # 派生出的临时子进程先等待这么多秒，再停掉本进程重载，留出时间把本次结果回给前端
            time.sleep(3)
            
            # 重建自己的连接，不复用父进程的 socket，避免请求相互串扰
            self._connect()
            rpc = self.rpc
            
            # 顺序与父进程原本完全一致：先删 → 再改 → 再加
            # 子进程已 setsid 脱离 supervisor 进程组，stop 旧自己时不会自杀
            for group in removed:
                _log(f"[info] 正在停止并删除: {group}")
                _stop_and_remove(rpc, group)
                _log(f"[info] {group} 已删除")
            
            for group in changed:
                _log(f"[info] 正在重载修改: {group}")
                _stop_and_remove(rpc, group)
                try:
                    rpc.supervisor.addProcessGroup(group)
                    _log(f"[info] {group} 已按新配置重新启动")
                except Exception as e:
                    _log(f"[error] add {group} 失败: {e}")
            
            for group in added:
                try:
                    rpc.supervisor.addProcessGroup(group)
                    _log(f"[info] 已启动新增: {group}")
                except Exception as e:
                    _log(f"[error] add {group} 失败: {e}")
                
            _log("[info] 全部配置应用完成\n===================================")
        except Exception as e:
            _log(f"[error] 失败: {e!r}")
        finally:
            os._exit(0)  # 子进程必须硬退出，不触发解释器清理逻辑

    def reloadConfig(self):
        """重新加载配置
        相当于 supervisorctl reread && supervisorctl update
        注意：reread && update 是以组为操作单位的，不是以进程为单位，
        如果你在配置里把多个进程进行了分组，
        那么即使只改了一个进程的配置，整个组都会受到影响。
        但是监听器不能在配置中自定义分组，所以一个监听器天然的就是一个组
        
        注意：如果发生变化的组正是本监听器自己（改参数或改段名都算），
        父进程里不能直接 stop/remove/add——一旦自己被停，后面的 add 新名
        等操作永远执行不到；而且父进程如果先 add 改名后的新组，旧进程还
        占着端口，新进程一启动就端口冲突直接挂。
        
        所以只要 changed/removed 里出现自己，父进程就完全不做任何变更动作，
        把 added/changed/removed 三个列表原样交给 fork 出来的子进程去串行
        执行：子进程 setsid 后已脱离 supervisor 进程组，不会被 killasgroup
        杀掉，能完整跑完「先删→再改→再加」的全部流程。
        """
        try:
            added, changed, removed = self._retry(self.rpc.supervisor.reloadConfig)[0]
            
            if not added and not changed and not removed:
                logger.info("ℹ️ 配置文件无变化")
                return
            else:
                logger.info(f"📋 检测到配置有变化 → 新增:{added if added else '无'} | 修改:{changed if changed else '无'} | 删除:{removed if removed else '无'}")
            
            # 认出「本监听器自己」的组名。
            # 首选 --exclude 直接传进来的名字（配置传参 --exclude %(program_name)s，
            # supervisor 会自动展开成 [eventlistener:xxx] 的 xxx，不用手写也不会写错），
            # 没传该参数时才退回 supervisord 注入的环境变量（向后兼容），
            # SUPERVISOR_GROUP_NAME == SUPERVISOR_PROCESS_NAME == %(program_name)s，
            # 因为监听器不能自定义分组，所以监听的组名与进程名是一样的
            exclude_names = set()
            if argsThis.exclude:
                for _n in argsThis.exclude.split(","):
                    _n = _n.strip()
                    if _n:
                        exclude_names.add(_n)
            else:
                _g = os.environ.get("SUPERVISOR_GROUP_NAME")
                if _g:
                    exclude_names.add(_g)
            
            # 只要 changed/removed 里出现自己（改参数/改段名/删自己），
            # 父进程就不动任何组，全部交给子进程串行处理——避免自己被停后，
            # 后续操作执行不到，也避免父进程抢先 add 新名导致端口冲突。
            self_in_changed = any(g in exclude_names for g in changed)
            self_in_removed = any(g in exclude_names for g in removed)
            if self_in_changed or self_in_removed:
                logger.info(f"♻️ 本监听器自身涉及本次变更(changed={[g for g in changed if g in exclude_names]}, "
                            f"removed={[g for g in removed if g in exclude_names]})，全部变更交付临时子进程执行")
                return self._self_update_via_child(added, changed, removed)
            
            # 自身未参与本次变更：父进程按原顺序直接处理，走以下逻辑
            # ========== 1. 处理删除的进程：必须先停，再移除 ==========
            for group in removed:
                try:
                    logger.info(f"⏳ 正在停止删除进程: {group}")
                    self._retry(self.rpc.supervisor.stopProcessGroup, group, True) # True，等进程完全退出再往下走
                    self._retry(self.rpc.supervisor.removeProcessGroup, group)
                    logger.info(f"🗑️ 已停止并删除: {group}")
                except Fault as e:
                    # 直接打印supervisor返回的具体错误，比如STILL_RUNNING/NO_PROCESS
                    logger.error(f"❌ 删除{group}失败，错误码:{e.faultCode}，原因:{e.faultString}")
                except Exception as e:
                    logger.error(f"❌ 删除{group}异常: {str(e)}")
            
            # ========== 2. 处理修改的进程：先停旧的→移除旧配置→加新配置自动启动 ==========
            for group in changed:
                try:
                    logger.info(f"⏳ 正在重载修改进程: {group}")
                    self._retry(self.rpc.supervisor.stopProcessGroup, group, True)
                    self._retry(self.rpc.supervisor.removeProcessGroup, group)
                    self._retry(self.rpc.supervisor.addProcessGroup, group)  # add会自动按新配置启动进程
                    logger.info(f"🔄 已重载修改: {group}")
                except Fault as e:
                    logger.error(f"❌ 重载{group}失败，错误码:{e.faultCode}，原因:{e.faultString}")
                except Exception as e:
                    logger.error(f"❌ 重载{group}异常: {str(e)}")
            
            # ========== 3. 处理新增的进程：直接add自动启动 ==========
            for group in added:
                try:
                    self._retry(self.rpc.supervisor.addProcessGroup, group)
                    logger.info(f"✅ 已启动新增: {group}")
                except Fault as e:
                    logger.error(f"❌ 启动{group}失败，错误码:{e.faultCode}，原因:{e.faultString}")
                except Exception as e:
                    logger.error(f"❌ 启动{group}异常: {str(e)}")
            
            logger.info("🎉 配置应用完成")
            return True
        
        except Exception as e:
            logger.error(f"❌ 连接supervisor失败: {str(e)}")
            traceback.print_exc()
            return False


sup = SupervisorProxy(RPC_TARGET, RPC_USER, RPC_PASSWD)


# ================= 2. WebSocket 服务 =================
async def ws_handler(websocket):
    """处理前端 WebSocket 连接（收 + 发）。websockets>=12 只传一个参数"""
    WS_CLIENTS.add(websocket)
    logger.info(f"前端已连接，当前连接数: {len(WS_CLIENTS)}")
    
    # 新连接一建立，立刻发全量快照
    try:
        all_procs = await asyncio.to_thread(sup.get_all_processes)
        await websocket.send(json.dumps({
            "type": "full_sync",
            "data": all_procs,
            "ts": time.time(),
        }, ensure_ascii=False))
    except Exception as e:
        logger.error(f"全量同步失败: {e}")
        
    try:
        async for raw_msg in websocket:
            try:
                msg = json.loads(raw_msg)
            except json.JSONDecodeError:
                continue
            
            msg_type = msg.get("type")
            
            # ---------- 操作单个进程指令：启动/停止/重启 ----------
            if msg_type == "command":
                action = msg.get("action")
                proc   = msg.get("process")
                req_id = msg.get("req_id")
                if not action or not proc:
                    continue
                logger.info(f"收到指令: {action} {proc}")
                
                # 在后台线程执行RPC，不阻塞事件循环
                if action == "start":
                    result = await asyncio.to_thread(sup.start_process, proc)
                elif action == "stop":
                    result = await asyncio.to_thread(sup.stop_process, proc)
                elif action == "restart":
                    result = await asyncio.to_thread(sup.restart_process, proc)
                else:
                    result = {"success": False, "error": f"未知操作: {action}"}
                
                await websocket.send(json.dumps({
                    "type": "command_result",
                    "req_id": req_id,
                    "process": proc,
                    "result": result,
                }, ensure_ascii=False))
            
            # ---------- 操作全部进程指令：启动全部/停止全部 ----------
            # 但是会把本监听器也给停止了，所以此方法前端已经删掉了
            elif msg_type == "commandAll":
                action = msg.get("action")
                req_id = msg.get("req_id")
                if not action:
                    continue
                logger.info(f"收到指令: {action}")
                
                if action == "startAll":
                    result = await asyncio.to_thread(sup.startAll)
                elif action == "stopAll":
                    result = await asyncio.to_thread(sup.stopAll)
                
                await websocket.send(json.dumps({
                    "type": "command_result",
                    "req_id": req_id,
                    "result": result,
                }, ensure_ascii=False))
            
            # ---------- 手动确认抖动已处理 ----------
            elif msg_type == "acknowledge_flap":
                proc = msg.get("process")
                req_id = msg.get("req_id")
                if proc:
                    logger.info(f"前端确认已处理抖动: {proc}")
                    result = await asyncio.to_thread(acknowledge_crash, proc)
                    # 先回复结果
                    await websocket.send(json.dumps({
                        "type": "command_result",
                        "req_id": req_id,
                        "process": proc,
                        "result": result,
                    }, ensure_ascii=False))
                    # 然后立即全量广播一次状态给所有前端（让警告消失）
                    all_procs = await asyncio.to_thread(sup.get_all_processes)
                    await broadcast(json.dumps({
                        "type": "full_sync",
                        "data": all_procs,
                        "ts": time.time(),
                    }, ensure_ascii=False))
            
            # ---------- 手动刷新当前节点（包括重新加载配置） ----------
            elif msg_type == "refresh":
                req_id = msg.get("req_id")
                logger.info(f"前端请求手动刷新当前节点")
                
                # 1，重新加载当前节点的配置文件
                await asyncio.to_thread(sup.reloadConfig)
                
                # 2，给当前请求的节点发送全量数据，手动刷新当前节点
                all_procs = await asyncio.to_thread(sup.get_all_processes)
                await websocket.send(json.dumps({
                    "type": "full_sync",
                    "data": all_procs,
                    "ts": time.time(),
                }, ensure_ascii=False))
                await websocket.send(json.dumps({
                    "type": "op_result",
                    "req_id": req_id,
                    "success": True,
                    "message": "刷新完成"
                }, ensure_ascii=False))
            
            # ---------- 重启整个 Supervisor ----------
            elif msg_type == "restart_supervisor":
                req_id = msg.get("req_id")
                logger.warning("前端请求重启Supervisor守护进程！")
                try:
                    
                    # 调用Supervisor RPC重启主进程，注意二者的区别：
                    # sup.rpc.supervisor.restart 拿到XML-RPC代理的方法对象，还没发请求；返回： 方法对象，（to_thread 可调用）
                    # sup.rpc.supervisor.restart() 立即发送RPC请求，执行完拿到返回值；返回：bool（True），（to_thread 不可调用）
                    
                    # 正确：传方法对象给 to_thread，由 to_thread 在子线程里调用它
                    await asyncio.to_thread(sup.rpc.supervisor.restart)#restart后面不带括号()，但是带上括号，虽然日志中提示错误，但是还是重启成功了
                    
                    # RPC调用成功后再回前端成功消息
                    await websocket.send(json.dumps({
                        "type": "op_result",
                        "req_id": req_id,
                        "success": True,
                        "message": "重启指令已发送，Supervisor正在重启，连接会短暂断开"
                    }, ensure_ascii=False))
                    
                except Exception as e:
                    logger.error(f"重启Supervisor失败: {e}")
                    await websocket.send(json.dumps({
                        "type": "op_result",
                        "req_id": req_id,
                        "success": False,
                        "message": str(e)
                    }, ensure_ascii=False))
    
    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        logger.error(f"WS 连接异常: {e}")
    finally:
        WS_CLIENTS.discard(websocket)
        logger.info(f"前端断开，当前连接数: {len(WS_CLIENTS)}")


async def broadcast(message: str):
    """向所有前端广播"""
    if not WS_CLIENTS:
        return
    dead = set()
    for ws in WS_CLIENTS:
        try:
            await ws.send(message)
        except Exception:
            dead.add(ws)
    for ws in dead:
        WS_CLIENTS.discard(ws)


def push_event(event: dict):
    """线程安全地投递事件到 asyncio 主循环"""
    if MAIN_LOOP is None:
        logger.warning("MAIN_LOOP 未就绪，事件被丢弃: %s", event.get("type"))
        return
    msg = json.dumps(event, ensure_ascii=False)
    try:
        asyncio.run_coroutine_threadsafe(broadcast(msg), MAIN_LOOP)
    except RuntimeError as e:
        logger.warning(f"事件投递失败: {e}")


def _port_in_use(host, port):
    """探测端口是否已有服务在监听。
    用 SO_REUSEADDR 选项尝试 bind：能 bind 上 -> 空闲；bind 不上（EADDRINUSE）-> 被占用。
    只用 bind 探测，不发起真实连接，不打扰对端。
    """
    probe_host = host
    if probe_host in ("", "*"):
        probe_host = "0.0.0.0"
    family = socket.AF_INET6 if ":" in probe_host else socket.AF_INET
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((probe_host, port))
        return False
    except OSError:
        return True
    finally:
        s.close()


def run_ws_server():
    """在独立线程里跑 WebSocket 服务"""
    global MAIN_LOOP
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    MAIN_LOOP = loop

    async def _serve():
        # 判断端口：如果已经被占用，直接跳过，不启动这个端口
        if _port_in_use(WS_HOST, WS_PORT):
            logger.warning(f"端口 {WS_HOST}:{WS_PORT} 已被占用，WebSocket 服务跳过启动")
            return

        async with websockets.serve(ws_handler, WS_HOST, WS_PORT, reuse_address=True):
            logger.info(f"WebSocket 服务已启动: ws://{WS_HOST}:{WS_PORT}")
            await asyncio.Future()

    loop.run_until_complete(_serve())


# ================= 3. 后台校准线程 =================
def calibration_daemon():
    """每 CALIBRATION_INTERVAL 秒全量广播一次真实状态，兜底校准纠偏"""
    while True:
        time.sleep(CALIBRATION_INTERVAL)
        all_procs = sup.get_all_processes()
        push_event({
            "type": "full_sync",
            "data": all_procs,
            "ts": time.time(), #全量同步时间戳
        })


# ================= 4. Supervisor 事件协议处理 =================
def write_stdout(s: str):
    sys.stdout.write(s)
    sys.stdout.flush()


def read_stdin_line() -> str:
    return sys.stdin.readline()


def parse_event_header(line: str) -> dict:
    header = {}
    for kv in line.strip().split(" "):
        if ":" in kv:
            k, v = kv.split(":", 1)
            header[k] = v
    return header


def parse_event_body(body: str) -> dict:
    data = {}
    for kv in body.strip().split(" "):
        if ":" in kv:
            k, v = kv.split(":", 1)
            data[k] = v
    return data


def main():
    threading.Thread(target=run_ws_server, daemon=True).start()
    
    for _ in range(50):
        if MAIN_LOOP is not None:
            break
        time.sleep(0.1)
    
    threading.Thread(target=calibration_daemon, daemon=True).start()
    
    logger.info("===============================\n")
    logger.info("Event Listener 准备就绪，等待 Supervisor 事件...")
    write_stdout("READY\n")
    
    while True:
        line = read_stdin_line()
        if not line:
            logger.info("stdin 已关闭，监听器退出")
            break
        
        '''
        以下就是事件监听器的功能实现，当进程发生变化时，通知前端。
        所有 PROCESS_STATE_* 事件都有的 3 个基础字段 processname groupname from_state
        除了默认的键值对集合以外，有时还会额外的加入 pid 键, 代表了启动进程的UNIX进程ID
        
        注意：pid 不只是现在运行状态的，也有可能代表已退出进程的，所以才有了前端替换 pid 的函数
        
        举例说明如下：
        PROCESS_STATE_RUNNING, 从 STARTING 转到 RUNNING, 此时的 pid 是现在正常运行的
        processname:cat groupname:cat from_state:STARTING pid:2766
        
        PROCESS_STATE_STOPPING, 从 RUNNING 或 STARTING 状态 转到 STOPPING 状态, 此时的 pid 是前一个状态的
        processname:cat groupname:cat from_state:STARTING pid:2766
        
        PROCESS_STATE_STOPPED, 从 STOPPING 转到 STOPPED, 此时的 pid 就是已退出进程的
        processname:cat groupname:cat from_state:STOPPING pid:2766
        
        PROCESS_STATE_BACKOFF, tries 表示在过渡到 RUNNING 或 FATAL 之前，此进程进入该状态的次数（tries 的值不会大于进程的“startretries”参数），当次数达到 startretries 时，就会进入 FATAL 状态
        processname:cat groupname:cat from_state:STOPPED tries:1
        
        PROCESS_STATE_EXITED, expected 代表进程是否以预期的退出码退出。如果退出码非预期，则为0，如果退出码符合预期，则为1
        processname:cat groupname:cat from_state:RUNNING expected:0 pid:2766
        
        事件的变化，过渡状态
        
        STARTING -> RUNNING -> STOPPING -> STOPPED -> STARTING
        
        STARTING -> STOPPING -> STOPPED
        
        STARTING -> BACKOFF -> FATAL
        
        RUNNING -> EXITED
        
        '''
        
        header = parse_event_header(line)
        eventname = header.get("eventname", "UNKNOWN")
        try:
            payload_len = int(header.get("len", "0"))
        except ValueError:
            payload_len = 0
        
        body = sys.stdin.read(payload_len) if payload_len > 0 else ""
        body_data = parse_event_body(body)
        
        proc_name = body_data.get("processname", "unknown")#进程名，不含组名
        group_name = body_data.get("groupname", "")#组名
        
        #亲测验证：当进程名与组名重名时，可以直接使用进程名，
        #此时组名对此进程依然有效，继续支持使用组名:进程名进行操作，
        #也继续支持对此组名进行操作，命令也会影响到此进程
        full_name = f"{group_name}:{proc_name}" if group_name and group_name != proc_name else proc_name
        
        # 抖动循环检测（精确版）：
        #   进入 RUNNING   → 标记该进程「能跑起来」，清理窗口外旧记录
        #   进入 STARTING  → 满足以下两个条件才计一次抖动：
        #       1) 该进程曾成功进入过 RUNNING（根本没起来的 FATAL/BACKOFF 不算）
        #       2) 从 EXITED 启动（运行中异常退出，被 Supervisor 自动拉起）
        #       → 从 STOPPED 启动（管理员手动 start/restart）不计入
        #       → 从 BACKOFF 启动（启动失败重试，进程没跑起来）不计入
        from_state = body_data.get("from_state", "")
        if eventname == "PROCESS_STATE_RUNNING":
            mark_running(full_name)#标记进程进入 RUNNING 状态
        elif eventname == "PROCESS_STATE_STARTING":
            record_restart(full_name, from_state=from_state)#记录进程 重启 计数
        
        is_flapping, flap_count, last_start, acknowledged = detect_crash_loop(full_name)
        
        # 新增逻辑，发生抖动，就停止此进程，由人工处理
        # 判断进程当前状态，如果已经停止了，就不再重复停止
        if AUTO_STOPPED and is_flapping and eventname not in ("PROCESS_STATE_STOPPED", "PROCESS_STATE_EXITED"):
            sup.stop_process(full_name)
        
        
        event = {
            "type": "state_change",
            "event": eventname,
            "process": full_name,
            "raw_process": proc_name,
            "group": group_name,
            "from_state": body_data.get("from_state", ""),
            "pid": body_data.get("pid", ""),
            "expected": body_data.get("expected", ""),
            "ts": time.time(), #事件时间戳
            "flapping": is_flapping,
            "flap_count": flap_count,
            "last_restart_ts": last_start,
            "acknowledged": acknowledged,
        }
        
        if is_flapping and eventname == "PROCESS_STATE_RUNNING":
            logger.warning(
                f"⚠️ 进程 {full_name} 频繁抖动！{CRASH_WINDOW_SECONDS}秒内已抖动 {flap_count} 次"
            )
        
        logger.info(f"事件: {eventname} | {full_name}{' [FLAPPING]' if is_flapping else ''}{' [ACK]' if acknowledged else ''}")
        push_event(event)
        
        write_stdout("RESULT 2\nOK")
        write_stdout("READY\n")
        

if __name__ == "__main__":
    main()
