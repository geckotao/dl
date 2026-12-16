import os, sys, threading, time, re, csv, io, datetime, winreg, ctypes, logging
from logging.handlers import TimedRotatingFileHandler
import pygame, tkinter as tk, webbrowser
from tkinter import messagebox
from flask import Flask, render_template, request, send_file, abort, jsonify, Response, send_from_directory
from flask_httpauth import HTTPBasicAuth
import portalocker
import database as db
import pystray
from PIL import Image, ImageDraw

# --- 路径与环境初始化 ---
if getattr(sys, 'frozen', False):
    base_path = sys._MEIPASS
    base_dir = os.path.dirname(sys.executable)
else:
    base_path = os.path.dirname(os.path.abspath(__file__))
    base_dir = base_path

template_folder = os.path.join(base_path, "templates")
app = Flask(__name__, template_folder=template_folder)
SOUND_DIR = os.path.join(base_dir, 'sound')
LOCK_FILE = os.path.join(base_dir, 'app.lock')
LOG_FILE = os.path.join(base_dir, 'bell_system.log')

# 配置文件日志轮转 (保留30天)
file_handler = TimedRotatingFileHandler(LOG_FILE, when='midnight', interval=1, backupCount=30, encoding='utf-8')
file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))

logger = logging.getLogger('BellSystem')
logger.setLevel(logging.INFO)
logger.addHandler(file_handler)
logger.addHandler(console_handler)

# 单实例锁
try:
    lock_file = open(LOCK_FILE, 'w')
    portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
except portalocker.LockException:
    try: messagebox.showerror("错误", "程序已经在运行！")
    except: pass
    sys.exit(1)

db.init_db()
auth = HTTPBasicAuth()

try:
    pygame.mixer.init()
    logger.info("Pygame mixer 初始化成功")
except Exception as e:
    logger.error(f"Pygame mixer init error: {e}")

@auth.verify_password
def verify_password(username, password):
    if username == 'admin': return db.verify_admin_password(password)
    return False

# --- 全局状态与锁 ---
ring_queue = []
ring_queue_lock = threading.Lock()
audio_lock = threading.Lock()
stop_event = threading.Event()
tk_root = None
is_manual_playing = False
manual_play_lock = threading.Lock()

def get_music_files():
    try: return [f for f in os.listdir(SOUND_DIR) if f.lower().endswith(('.mp3', '.wav', '.ogg'))]
    except: return []

# --- 手动广播核心逻辑 ---
def manual_play(sound_file, volume):
    global is_manual_playing
    sound_path = os.path.join(SOUND_DIR, sound_file)
    if not os.path.exists(sound_path):
        return False, "文件不存在"
    with manual_play_lock:
        is_manual_playing = True
        with ring_queue_lock:
            ring_queue.clear()
        with audio_lock:
            pygame.mixer.music.stop()
            pygame.mixer.music.load(sound_path)
            pygame.mixer.music.set_volume(volume / 100.0)
            pygame.mixer.music.play()
    db.add_log(time.strftime("%Y-%m-%d %H:%M:%S"), 0, sound_file, 'MANUAL', f'手动播放开始 (音量:{volume}%)')
    logger.info(f"手动播放启动: {sound_file}")
    return True, "手动播放已启动，定时任务已暂停"

def manual_stop():
    global is_manual_playing
    with manual_play_lock:
        with audio_lock:
            pygame.mixer.music.stop()
        is_manual_playing = False
    db.add_log(time.strftime("%Y-%m-%d %H:%M:%S"), 0, '', 'MANUAL', '手动播放停止')
    logger.info("手动播放已停止")
    return True, "已停止，定时任务已恢复"

# --- 核心打铃引擎 ---
def ring_checker():
    if not hasattr(ring_checker, 'triggered_rules'):
        ring_checker.triggered_rules = set()
        ring_checker.last_time = ""
        
    while not stop_event.is_set():
        try:
            if db.get_config('paused') == '1':
                time.sleep(0.5); continue
            with manual_play_lock:
                if is_manual_playing:
                    time.sleep(0.5); continue
                    
            current_date = time.strftime("%Y-%m-%d")
            current_time = time.strftime("%H:%M:%S")
            current_weekday = time.strftime("%a")
            
            if current_time != ring_checker.last_time:
                ring_checker.triggered_rules.clear()
                ring_checker.last_time = current_time
                
            holiday = db.get_holiday_by_date(current_date)
            if holiday and holiday['type'] == 'blacklist': 
                time.sleep(0.5); continue
            is_whitelist = holiday and holiday['type'] == 'whitelist'
            
            for rule in db.get_rules():
                if not rule.get('is_active', 1): continue
                target_date = rule.get('target_date', '')
                if target_date and target_date != current_date:
                    continue
                    
                target_dt = datetime.datetime.strptime(rule['time'], "%H:%M:%S") - datetime.timedelta(minutes=rule['offset_minutes'])
                
                if current_time == target_dt.strftime("%H:%M:%S"):
                    rule_key = (rule.get('id'), current_time)
                    if rule_key in ring_checker.triggered_rules:
                        continue 
                    
                    if target_date:
                        with ring_queue_lock: 
                            ring_queue.append({'sound_file': rule['sound_file'], 'volume': rule['volume'], 'rule_id': rule['id']})
                        db.set_rule_active(rule['id'], 0) 
                    else:
                        if is_whitelist or rule['weekdays'] == 'Everyday' or current_weekday in rule['weekdays']:
                            with ring_queue_lock: 
                                ring_queue.append({'sound_file': rule['sound_file'], 'volume': rule['volume'], 'rule_id': rule['id']})

                    ring_checker.triggered_rules.add(rule_key)
                    
            time.sleep(0.5)
        except Exception as e:
            logger.error(f"ring_checker 线程发生异常: {e}")
            time.sleep(1)

def ring_player():
    global is_manual_playing
    while not stop_event.is_set():
        if db.get_config('paused') == '1':
            time.sleep(0.1); continue
        with manual_play_lock:
            if is_manual_playing:
                if not pygame.mixer.music.get_busy():
                    is_manual_playing = False
                else:
                    time.sleep(0.1); continue
        with ring_queue_lock:
            if not ring_queue: 
                time.sleep(0.1); continue
            item = ring_queue.pop(0)
        sound_path = os.path.join(SOUND_DIR, item['sound_file'])
        if not os.path.exists(sound_path):
            db.add_log(time.strftime("%Y-%m-%d %H:%M:%S"), item['rule_id'], item['sound_file'], 'ERROR', '文件不存在')
            logger.error(f"定时播放失败，文件不存在: {item['sound_file']}")
            continue
        try:
            with audio_lock:
                pygame.mixer.music.load(sound_path)
                pygame.mixer.music.set_volume(item['volume'] / 100.0)
                pygame.mixer.music.play()
            db.add_log(time.strftime("%Y-%m-%d %H:%M:%S"), item['rule_id'], item['sound_file'], 'SUCCESS', '定时播放开始')
            logger.info(f"定时播放开始: {item['sound_file']}")
            while pygame.mixer.music.get_busy():
                if stop_event.is_set() or db.get_config('paused') == '1':
                    with audio_lock: pygame.mixer.music.stop(); break
                time.sleep(0.1)
        except Exception as e:
            db.add_log(time.strftime("%Y-%m-%d %H:%M:%S"), item['rule_id'], item['sound_file'], 'ERROR', str(e))
            logger.error(f"定时播放异常: {item['sound_file']} - {e}")

# --- 系统托盘功能 ---
def get_icon_path():
    if getattr(sys, 'frozen', False):
        # 从 PyInstaller 打包内置的资源目录读取
        return os.path.join(sys._MEIPASS, 'app.ico')
    else:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'app.ico')

def create_tray_icon():
    icon_path = get_icon_path()
    if os.path.exists(icon_path):
        try:
            img = Image.open(icon_path).convert('RGBA').resize((64, 64), Image.Resampling.LANCZOS)
            return img
        except Exception as e:
            logger.warning(f"加载 app.ico 失败: {e}")
    image = Image.new('RGBA', (64, 64), color=(0, 123, 255, 255))
    dc = ImageDraw.Draw(image)
    dc.text((15, 20), "Bell", fill='white')
    return image

def on_tray_open(icon, item):
    if tk_root: tk_root.deiconify()
    webbrowser.open(f'http://127.0.0.1:{db.get_config("port")}')

def on_tray_quit(icon, item):
    icon.stop()
    cleanup()

def run_tray():
    icon = pystray.Icon("bell_system", create_tray_icon(), "打铃系统 by geckotao", menu=pystray.Menu(
        pystray.MenuItem("打开设置界面", on_tray_open),
        pystray.MenuItem("退出程序", on_tray_quit)
    ))
    icon.run()

# --- 路由定义 ---
@app.route('/')
@auth.login_required
def index():
    return render_template('index.html', 
                           music_files=get_music_files(), 
                           paused=db.get_config('paused') == '1',
                           current_port=db.get_config('port')) # 🌟 传递当前端口给前端

@app.route('/audio/<path:filename>')
@auth.login_required
def serve_audio(filename):
    return send_from_directory(SOUND_DIR, filename)

@app.route('/toggle_pause', methods=['POST'])
@auth.login_required
def toggle_pause():
    new_status = '0' if db.get_config('paused') == '1' else '1'
    db.set_config('paused', new_status)
    logger.info(f"系统打铃状态切换为: {'暂停' if new_status == '1' else '运行'}")
    return jsonify({"status": new_status})

@app.route('/api/manual_play', methods=['POST'])
@auth.login_required
def api_manual_play():
    sound_file = request.form.get('sound_file')
    volume = int(request.form.get('volume', 100))
    success, msg = manual_play(sound_file, volume)
    return jsonify({"success": success, "message": msg})

@app.route('/api/manual_stop', methods=['POST'])
@auth.login_required
def api_manual_stop():
    success, msg = manual_stop()
    return jsonify({"success": success, "message": msg})

# 查询手动播放状态的接口
@app.route('/api/manual_status')
@auth.login_required
def api_manual_status():
    global is_manual_playing
    with manual_play_lock:
        # 双重保险：如果标记为播放中，但 pygame 实际上已经不 busy 了，自动纠正状态
        if is_manual_playing and not pygame.mixer.music.get_busy():
            is_manual_playing = False
        return jsonify({"is_playing": is_manual_playing})
@auth.login_required
def api_manual_stop():
    success, msg = manual_stop()
    return jsonify({"success": success, "message": msg})

@app.route('/api/auto_start', methods=['GET', 'POST'])
@auth.login_required
def api_auto_start():
    if request.method == 'GET': return jsonify({"status": db.get_config('auto_start')})
    enable = request.form.get('enable') == '1'
    cmd = f'"{sys.executable}"' if getattr(sys, 'frozen', False) else f'pythonw "{os.path.abspath(__file__)}"'
    success = False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE | winreg.KEY_READ)
        if enable: winreg.SetValueEx(key, "SmartBellSystem", 0, winreg.REG_SZ, cmd)
        else:
            try: winreg.DeleteValue(key, "SmartBellSystem")
            except FileNotFoundError: pass
        winreg.CloseKey(key)
        success = True
        db.set_config('auto_start', '1' if enable else '0')
        logger.info(f"开机自启设置为: {enable}")
    except Exception as e: 
        logger.error(f"注册表操作失败: {e}")
    return jsonify({"success": success, "status": '1' if enable else '0'})

# 修改 Web 访问端口 API
@app.route('/api/change_port', methods=['POST'])
@auth.login_required
def api_change_port():
    new_port = request.form.get('port')
    if not new_port.isdigit() or not (1024 <= int(new_port) <= 65535):
        return jsonify({"status": "error", "msg": "端口号必须在 1024-65535 之间"}), 400
    
    db.set_config('port', new_port)
    logger.info(f"Web 访问端口已修改为: {new_port} (需重启生效)")
    return jsonify({"status": "success", "msg": "端口已修改，请完全退出程序并重新打开以生效！"})

@app.route('/api/rules')
@auth.login_required
def api_rules(): return jsonify(db.get_rules())

@app.route('/api/timeline')
@auth.login_required
def api_timeline():
    current_date = time.strftime("%Y-%m-%d")
    current_weekday = time.strftime("%a") # 获取英文缩写如 Mon, Tue
    
    holiday = db.get_holiday_by_date(current_date)
    events = []
   
    # 如果今天是黑名单，直接返回空列表
    if holiday and holiday['type'] == 'blacklist':
        return jsonify({"events": [], "holiday": holiday})
        
    is_whitelist = holiday and holiday['type'] == 'whitelist'
    
    for rule in db.get_rules():
        if not rule.get('is_active', 1): 
            continue
            
        target_date = rule.get('target_date', '')

        if target_date:
            if target_date != current_date:
                continue # 日期不对，直接跳过，不管它是明天的还是后天的
        
        if not target_date: # 这是循环任务
             if is_whitelist or rule['weekdays'] == 'Everyday' or current_weekday in rule['weekdays']:
                 pass # 通过检查，准备添加
             else:
                 continue # 不匹配星期，跳过
              
        events.append({
            'time': rule['time'],
            'desc': rule['description'] or rule['sound_file'],
            'is_single': bool(target_date) 
        })

    events.sort(key=lambda x: x['time'])
    
    return jsonify({"events": events, "holiday": holiday})

@app.route('/save_rule', methods=['POST'])
@auth.login_required
def save_rule():
    data = request.form
    weekdays = 'Everyday' if not data.getlist('weekday') else ','.join(data.getlist('weekday'))
    target_date = data.get('target_date', '') 
    
    if data.get('id'):
        db.update_rule(data['id'], data['time'], data['sound_file'], weekdays, data.get('description'), int(data.get('volume', 100)), int(data.get('offset', 0)), target_date)
    else:
        db.add_rule(data['time'], data['sound_file'], weekdays, data.get('description'), int(data.get('volume', 100)), int(data.get('offset', 0)), target_date)
    return jsonify({"status": "success"})

@app.route('/delete_rule/<int:id>', methods=['POST'])
@auth.login_required
def delete_rule(id):
    db.delete_rule(id)
    return jsonify({"status": "success"})

@app.route('/holidays', methods=['GET', 'POST'])
@auth.login_required
def holidays():
    if request.method == 'POST':
        db.add_holiday(request.form['date'], request.form['type'], request.form.get('description'))
        return jsonify({"status": "success"})
    return jsonify(db.get_holidays())

@app.route('/delete_holiday/<int:id>', methods=['POST'])
@auth.login_required
def delete_holiday(id):
    db.delete_holiday(id)
    return jsonify({"status": "success"})

@app.route('/logs')
@auth.login_required
def logs(): return jsonify(db.get_logs(200))

@app.route('/export_csv')
@auth.login_required
def export_csv():
    rules = db.get_rules()
    si = io.StringIO()
    cw = csv.DictWriter(si, fieldnames=['time', 'sound_file', 'weekdays', 'description', 'volume', 'offset_minutes', 'target_date'])
    cw.writeheader()
    for rule in rules:
        cw.writerow({
            'time': rule['time'],
            'sound_file': rule['sound_file'],
            'weekdays': rule['weekdays'],
            'description': rule.get('description', ''),
            'volume': rule['volume'],
            'offset_minutes': rule['offset_minutes'],
            'target_date': rule.get('target_date', '')
        })
    
    output = io.BytesIO()
    output.write(b'\xef\xbb\xbf')  # 添加 UTF-8 BOM，防止 Excel 打开中文乱码
    output.write(si.getvalue().encode('utf-8'))
    output.seek(0)
    return Response(output, mimetype="text/csv", headers={"Content-disposition": "attachment; filename=rules_export.csv"})

@app.route('/import_csv', methods=['POST'])
@auth.login_required
def import_csv():
    file = request.files.get('file')
    if not file:
        return jsonify({"status": "error", "msg": "未选择文件"}), 400
        
    try:
        content = file.stream.read().decode('utf-8-sig')
        stream = io.StringIO(content, newline=None)
        reader = csv.DictReader(stream)
        count = 0
        errors = []
        for index, row in enumerate(reader, start=2): # start=2 因为第1行是表头
            try:
                time_str = row.get('time', '').strip()
                # 校验时间格式
                if not re.match(r'^([0-1]\d|2[0-3]):([0-5]\d):([0-5]\d)$', time_str):
                    errors.append(f"第{index}行时间格式错误: {time_str}")
                    continue
                    
                sound_file = row.get('sound_file', '').strip()
                if not sound_file:
                    errors.append(f"第{index}行缺少铃声文件")
                    continue

                offset = int(row.get('offset_minutes', row.get('offset', 0)))
                target_date = row.get('target_date', '').strip()
                weekdays = row.get('weekdays', 'Everyday').strip()
                description = row.get('description', '').strip()
                volume = int(row.get('volume', 100))
                
                db.add_rule(time_str, sound_file, weekdays, description, volume, offset, target_date)
                count += 1
            except Exception as e:
                errors.append(f"第{index}行数据解析失败: {str(e)}")
                continue
                
        logger.info(f"成功导入 {count} 条 CSV 规则")
        if errors:
            logger.warning(f"CSV导入存在部分错误: {errors}")

        return jsonify({
            "status": "success", 
            "count": count,
            "errors": errors
        })
        
    except Exception as e:
        logger.error(f"CSV导入文件处理异常: {e}")
        return jsonify({"status": "error", "msg": str(e)}), 500

@app.route('/download_template')
@auth.login_required
def download_template():
    csv_data = "time,sound_file,weekdays,description,volume,offset_minutes\n08:00:00,bell.mp3,Everyday,上课铃,100,0\n"
    return Response(csv_data, mimetype="text/csv", headers={"Content-disposition": "attachment; filename=template.csv"})

@app.route('/change_password', methods=['POST'])
@auth.login_required
def change_password():
    if db.verify_admin_password(request.form.get('old_password')):
        db.change_admin_password(request.form.get('new_password'))
        logger.info("管理员密码已修改")
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "msg": "旧密码错误"}), 400

@app.route('/preview/<path:sound_file>')
@auth.login_required
def preview(sound_file):
    path = os.path.join(SOUND_DIR, sound_file.replace('sound/', ''))
    try:
        pygame.mixer.music.load(path)
        pygame.mixer.music.set_volume(0.5)
        pygame.mixer.music.play()
        return jsonify({"status": "playing"})
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route('/preview/stop', methods=['POST'])
@auth.login_required
def stop_preview():
    pygame.mixer.music.stop()
    return jsonify({"status": "stopped"})

def cleanup():
    logger.info("程序正在退出，执行清理工作...")
    stop_event.set()
    pygame.mixer.quit()
    # 恢复系统默认电源状态 (允许睡眠)
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000) # ES_CONTINUOUS
    except:
        pass
    try:
        portalocker.unlock(lock_file)
        lock_file.close()
        os.remove(LOCK_FILE)
    except: pass
    os._exit(0)

if __name__ == '__main__':
    os.makedirs(SOUND_DIR, exist_ok=True)
    
    # 阻止系统睡眠和关闭显示器
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_DISPLAY_REQUIRED = 0x00000002
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        logger.info("已启用防系统休眠策略")
    except Exception as e:
        logger.warning(f"防休眠设置失败 (非Windows系统?): {e}")

    threading.Thread(target=ring_checker, daemon=True).start()
    threading.Thread(target=ring_player, daemon=True).start()
    threading.Thread(target=run_tray, daemon=True).start()
    
    port = int(db.get_config('port'))
    logger.info(f"Web 服务启动在端口: {port}")
    flask_thread = threading.Thread(target=app.run, kwargs={'host': '0.0.0.0', 'port': port, 'debug': False, 'use_reloader': False}, daemon=True)
    flask_thread.start()
    
    tk_root = tk.Tk()
    tk_root.title("打铃系统 (控制台)")
    tk_root.geometry("350x120")
    icon_path = get_icon_path()
    if os.path.exists(icon_path) and sys.platform == 'win32': 
        tk_root.iconbitmap(icon_path)
    tk.Label(tk_root, text="程序已最小化至系统托盘\n右键右下角托盘图标可打开设置或退出", fg="blue", font=("微软雅黑", 10)).pack(pady=30)
    tk_root.protocol("WM_DELETE_WINDOW", lambda: tk_root.withdraw())
    try: 
        tk_root.mainloop()
    except KeyboardInterrupt: 
        cleanup()