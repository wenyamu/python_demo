## 省流版
> 容器运行后，直接可以在web端在线管理程序

### 创建 docker 容器
```
docker compose -f python.yml up -d
```

### 进入容器
```
docker exec -it supervisortest sh
```

## 下面是详细讲解（当你想自创建容器时的操作步骤）

### 安装 supervisor
```
python3 -m pip install supervisor websockets && \
mkdir -p /etc/supervisor && \
echo_supervisord_conf > /etc/supervisor/supervisord.conf
```

### 过滤配置文件的注释（可选项，过滤代码只支持 debian 系统）
```
cp /etc/supervisor/supervisord.conf /etc/supervisor/supervisord.conf.bak && \
grep -Ev '^\s*[;#]' /etc/supervisor/supervisord.conf.bak | cat -s > /etc/supervisor/supervisord.conf
```

### 配置 supervisor
```
cat >> /etc/supervisor/supervisord.conf <<EOF
; 引入需要管理的程序配置文件
[include]
files = /pythonapp/conf.d/*.ini /pythonapp/conf.d/*.conf
EOF
```

### 配置子程序配置项
```
mkdir -p /pythonapp/conf.d && \
cat > /pythonapp/conf.d/default.ini <<EOF
; 进程状态监听器配合websockets
[eventlistener:process_state]
command = python3 /pythonapp/process_state.py --port 9527
events = PROCESS_STATE
autostart = true
buffer_size = 10
autorestart = true
startsecs = 1
environment = TZ="Asia/Shanghai"

; 配置文件管理程序
[program:config_agent]
command = python3 /pythonapp/config_agent.py --port 9529
autostart = true
autorestart = true
startsecs = 1
environment = TZ="Asia/Shanghai"
EOF
```

### 运行 supervisor
```
TZ=Asia/Shanghai /usr/local/bin/supervisord -c /etc/supervisor/supervisord.conf
```
