import gradio as gr
import tempfile
import re
import requests
import socket
import urllib3
import sys
from datetime import datetime
from dotenv import load_dotenv
import base64

# ========== 条件导入：仅在 Windows 系统下导入 winreg，Linux/Mac 跳过 ==========
try:
    import winreg
except ImportError:
    winreg = None

# 关闭SSL黄色警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
load_dotenv()

# ===================== 核心配置：保存目录（自动兼容Windows/Linux，普通用户无权限问题） =====================
import os
if sys.platform.startswith("win"):
    # Windows本地运行，使用系统临时文件夹，规避路径权限报错
    SAVE_DIR = os.path.join(tempfile.gettempdir(), "radio-ai")
else:
    # Linux服务器使用当前用户家目录，无需root权限
    SAVE_DIR = os.path.expanduser("~/radio-ai-data")
UPLOAD_IMG_DIR = os.path.join(SAVE_DIR, "upload_imgs/")  # 上传图片保存目录
os.makedirs(SAVE_DIR, exist_ok=True)
os.makedirs(UPLOAD_IMG_DIR, exist_ok=True)


# ===================== 核心工具函数 =====================
def count_chinese_chars(text):
    """仅统计中文字符数（排除标点、空格、英文数字），匹配作文字数统计标准"""
    chinese_pattern = re.compile(r'[\u4e00-\u9fa5]')
    return len(chinese_pattern.findall(text))


def get_chat_msg(chat_item, role_type):
    """自动识别格式，不管是列表/字典都能正确取值"""
    try:
        if isinstance(chat_item, dict) and "content" in chat_item:
            return chat_item["content"]
        elif isinstance(chat_item, list):
            return chat_item[0] if role_type == "user" else chat_item[1]
        else:
            return str(chat_item)
    except:
        return str(chat_item)


def get_download_file_path():
    """生成聊天记录保存路径，返回完整文件路径和文件名"""
    save_filename = f"AI聊天记录_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    save_path = os.path.join(SAVE_DIR, save_filename)
    return save_path, save_filename


def img_to_base64(img_path):
    """图片转base64，用于API传输解析"""
    with open(img_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def save_upload_img(img_file):
    """保存上传的图片，返回图片路径（适配Gradio filepath类型）"""
    if not img_file or img_file == "":
        return None
    # 生成唯一文件名，避免重复
    img_suffix = img_file.split(".")[-1].lower()
    img_filename = f"upload_img_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{img_suffix}"
    img_save_path = os.path.join(UPLOAD_IMG_DIR, img_filename)
    # 复制上传的图片到指定目录
    with open(img_file, "rb") as src, open(img_save_path, "wb") as dst:
        dst.write(src.read())
    return img_save_path


# ===================== AI对话核心类（支持图片上传） =====================
class AIChatCore:
    def __init__(self):
        self.HUOSHAN_API_KEY = os.getenv("HUOSHAN_API_KEY", "575d4008-3241-42ef-b241-1b9d573ab5cb")
        self.HUOSHAN_API_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
        self.HUOSHAN_MODEL = "doubao-seed-2-0-lite-260428"
        self.chat_context = []  # 多轮上下文记忆

    def _extract_word_count(self, user_text):
        num_match = re.search(r"(\d+)字", user_text)
        if num_match:
            return int(num_match.group(1))

        chinese_num_map = {
            "零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
            "十": 10, "百": 100, "千": 1000
        }
        chinese_num_pattern = re.compile(r"([零一二三四五六七八九十百千]+)")
        chinese_matches = chinese_num_pattern.findall(user_text)
        if not chinese_matches:
            if "百" in user_text:
                return 100
            elif "千" in user_text:
                return 1000
            return 800

        chinese_num_str = chinese_matches[0]
        total, current_digit = 0, 0
        for char in chinese_num_str:
            val = chinese_num_map[char]
            if val >= 100:
                if current_digit == 0: current_digit = 1
                total += current_digit * val
                current_digit = 0
            else:
                if char == "十":
                    current_digit = 10 if current_digit == 0 else current_digit * 10 + val
                else:
                    current_digit = current_digit * 10 + val
        total += current_digit
        final_num = total if total > 0 else 800
        return final_num if final_num >= 100 else 800

    def _analyze_user_intent(self, user_text):
        """识别用户需求，标记作文/普通对话"""
        intent = {
            "is_long_text": False,
            "need_structure": False,
            "is_normal_chat": True,
            "is_academic": False,
            "is_book_content": False,
            "target_word_count": self._extract_word_count(user_text),
            "max_token_est": 0
        }
        structure_keywords = r"作文|议论文|记叙文|说明文|演讲稿|标题|论文|论著|书籍|AI书|小说|章节|正文|书稿"
        if re.search(structure_keywords, user_text):
            intent["need_structure"] = True
            intent["is_normal_chat"] = False
            if re.search(r"论文|论著", user_text): intent["is_academic"] = True
            if re.search(r"书籍|AI书|小说", user_text): intent["is_book_content"] = True
        if intent["target_word_count"] >= 800: intent["is_long_text"] = True
        intent["max_token_est"] = int(intent["target_word_count"] * 2.0)
        if intent["is_academic"] or intent["is_book_content"]:
            intent["max_token_est"] = min(intent["max_token_est"], 20000)
        return intent

    def _get_dynamic_params(self, intent):
        """动态调整生成参数，适配长文本/普通对话，优先速度"""
        params = {
            "temperature": 0.7, "max_tokens": intent["max_token_est"],
            "top_p": 0.8, "do_sample": True, "num_beams": 1, "timeout": 60,
            "stream": True
        }
        if intent["is_long_text"] or intent["need_structure"]:
            params["timeout"] = 300
            params["temperature"] = 0.3
            params["top_p"] = 0.6
            params["num_beams"] = 1
            params["do_sample"] = False
        if intent["need_structure"] and intent["target_word_count"] <= 500:
            params["max_tokens"] = int(intent["target_word_count"] * 1.5)
            params["do_sample"] = False
        if intent["is_normal_chat"]:
            params["max_tokens"] = 1024
            params["temperature"] = 0.8
            params["do_sample"] = True
        return params

    def _optimize_structured_prompt(self, user_text, intent):
        """优化生成指令，精简提示词提速"""
        if intent["is_normal_chat"]:
            return f"你是友好智能的多模态助手，回应自然流畅简洁。用户输入：{user_text}"
        target_count = intent["target_word_count"]
        if intent["need_structure"]:
            content_requirement = "论文论点清晰逻辑严谨；" if intent["is_academic"] else "作文结构清晰有案例；"
            return f"{user_text}\n要求：1.字数{target_count}±50中文；2.#标题分段Markdown；3.内容充实；4.仅输出正文标题无多余话".strip()
        elif intent["is_book_content"]:
            return f"{user_text}\n纯文本分段，语言流畅控制字数".strip()

    def _get_topic_supplement(self, text):
        """作文补充素材"""
        if any(k in text for k in ["修鞋匠", "张叔", "修鞋", "手艺人"]):
            return [
                " 腿脚不便老人修鞋，他免费加厚耐磨底，不肯多收钱，邻里十分信任他。",
                " 学生赶火车拉链损坏，十分钟修好只收半价，常年备好雨伞矿泉水待客。",
                " 风雨天主动帮路人擦干净鞋上泥水，待人真诚，大家都专程绕路找他修鞋。"
            ]
        elif any(k in text for k in ["老师", "班主任", "讲台", "教室"]):
            return [
                " 每天早到开窗整理教具，学生走神温和提醒，课后耐心开导情绪低落学生。",
                " 学生缺课放学后免费补课，家长礼品全部婉拒，教书育人是本分。",
                " 发现学生冬日赤脚，悄悄赠送保暖棉鞋，多年后学生专程返校道谢。"
            ]
        else:
            return [
                "生活平凡小事最有温度，细腻细节更容易打动读者，让文章主题饱满。",
                "名人典故可以提升文章深度，合理穿插能轻松达标字数，增强说服力。",
                "身边亲友真实经历不用虚构，朴实素材自带生活气息，写作更简单。"
            ]

    def _adjust_text_to_target_length(self, text, target_count):
        """二次调整字数"""
        current_count = count_chinese_chars(text)
        if abs(current_count - target_count) <= 50:
            return text

        paragraphs = re.split(r"\n+", text.strip())
        title, content_paragraphs = "", paragraphs
        if paragraphs and paragraphs[0].startswith("#"):
            title = paragraphs[0]
            content_paragraphs = paragraphs[1:]

        final_text = text
        # 字数过多精简
        if current_count > target_count + 50:
            if len(content_paragraphs) >= 3:
                start = content_paragraphs[0].split("。")[0] + "。"
                middle = ["。".join(p.split("。")[:2]) + "。" for p in content_paragraphs[1:-1]]
                end = content_paragraphs[-1].split("。")[0] + "。"
                adjusted_content = "\n".join([start] + middle + [end])
                adjusted = f"{title}\n{adjusted_content}" if title else adjusted_content
                if count_chinese_chars(adjusted) > target_count + 50:
                    adjusted = adjusted[:int(len(adjusted) * target_count / current_count)]
                final_text = adjusted
            else:
                adjusted_content = text[:int(len(text) * target_count / current_count)]
                final_text = f"{title}\n{adjusted_content}" if title else adjusted_content

        # 字数不足补充
        shortage = target_count - current_count
        if shortage > 0 and len(content_paragraphs) > 0:
            topic_supplements = self._get_topic_supplement(text)
            middle_idx = len(content_paragraphs) // 2
            supplement_content = "".join(
                [topic_supplements[i % len(topic_supplements)] for i in range(shortage // 60 + 1)])
            content_paragraphs[middle_idx] += supplement_content
            final_content = "\n".join(content_paragraphs)
            final_text = f"{title}\n{final_content}" if title else final_content

        # 兜底
        if count_chinese_chars(final_text) < target_count:
            final_text += " 平凡细碎的温暖拼凑生活本真，心怀温柔看待世间万物，便是文字传递的力量。"
        return final_text

    def calculate(self, expr):
        """¥开头数学计算"""
        try:
            valid_expr = re.sub(r"[^0-9+\-*/()\.]", "", expr)
            if (not valid_expr or valid_expr.count(".") > 1 or re.search(r"[+\-*/]{2,}", valid_expr)
                    or re.match(r"^[+\-*/]", valid_expr) or re.search(r"[+\-*/]$", valid_expr)):
                return None
            result = eval(valid_expr, {"__builtins__": None}, {})
            result = round(result, 2) if isinstance(result, float) else result
            return f"✅ 计算结果：{valid_expr} = {result}"
        except:
            return None

    def clear_context(self):
        self.chat_context = []

    def get_huoshan_response(self, user_text, img_path=None):
        """对话核心请求，保留20轮完整记忆"""
        if "¥" in user_text:
            calc_res = self.calculate(user_text)
            return calc_res if calc_res else "❌ 格式错误，示例 ¥100+50*3"

        user_intent = self._analyze_user_intent(user_text)
        optimized_text = self._optimize_structured_prompt(user_text, user_intent)
        gen_params = self._get_dynamic_params(user_intent)

        if len(self.chat_context) % 2 != 0:
            self.chat_context = self.chat_context[:-1]

        msg_content = [{"type": "text", "text": optimized_text}]
        if img_path and os.path.exists(img_path):
            img_base64 = img_to_base64(img_path)
            msg_content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_base64}"}})

        self.chat_context.append({"role": "user", "content": msg_content})
        # 保留20轮对话，最多40条上下文
        if len(self.chat_context) > 40:
            self.chat_context = self.chat_context[-40:]

        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.HUOSHAN_API_KEY}"}
        data = {
            "model": self.HUOSHAN_MODEL, "messages": self.chat_context,
            "temperature": gen_params["temperature"], "max_tokens": gen_params["max_tokens"],
            "top_p": gen_params["top_p"], "do_sample": gen_params["do_sample"], "num_beams": gen_params["num_beams"],
            "stream": gen_params["stream"]
        }

        proxies = {k: v for k, v in {"http": os.getenv("HTTP_PROXY", ""), "https": os.getenv("HTTPS_PROXY", "")}.items()
                   if v}

        with requests.Session() as session:
            for attempt in range(2):
                try:
                    res = session.post(
                        self.HUOSHAN_API_URL, headers=headers, json=data,
                        timeout=gen_params["timeout"], verify=False, proxies=proxies,
                        stream=gen_params["stream"]
                    )
                    if res.status_code != 200:
                        print(f"接口异常 {res.status_code}: {res.text}")
                        continue
                    res.raise_for_status()

                    full_content = ""
                    if gen_params["stream"]:
                        for line in res.iter_lines():
                            if not line:
                                continue
                            line = line.decode("utf-8")
                            if line.startswith("data: "):
                                line_data = line[6:]
                                if line_data == "[DONE]":
                                    break
                                try:
                                    import json
                                    chunk = json.loads(line_data)
                                    delta = chunk["choices"][0]["delta"]
                                    if "content" in delta:
                                        full_content += delta["content"]
                                except:
                                    continue
                    else:
                        full_content = res.json()["choices"][0]["message"]["content"].strip()

                    ai_content = full_content.strip()
                    if user_intent["need_structure"]:
                        ai_content = self._adjust_text_to_target_length(ai_content, user_intent["target_word_count"])

                    self.chat_context.append({"role": "assistant", "content": ai_content})
                    if user_intent["need_structure"]:
                        cnt = count_chinese_chars(ai_content)
                        return f"{ai_content}\n（目标{user_intent['target_word_count']}字，实际{cnt}字）"
                    return ai_content
                except requests.exceptions.Timeout:
                    print(f"第{attempt + 1}次请求超时，重试")
                    continue
                except Exception as e:
                    print(f"请求异常 {str(e)}")
                    continue
        return """❌ API调用失败排查：
1. 火山密钥有效、账户有余额
2. 服务器可访问ark.cn-beijing.volces.com
3. 图片小于5M，jpg/png格式
4. 等待一分钟重试避免限流"""


chat_core = AIChatCore()


# ===================== 回调函数 =====================
def chat_fn(message, img_file, chatbot_history):
    chatbot_history = chatbot_history or []
    if not message.strip() and not img_file:
        return chatbot_history, message, None, "⚠️ 文本/图片至少填一项"
    img_path = save_upload_img(img_file) if img_file else None
    reply = chat_core.get_huoshan_response(message, img_path)
    user_msg = message + ("\n[上传图片]" if img_path else "")
    chatbot_history.append({"role": "user", "content": user_msg})
    chatbot_history.append({"role": "assistant", "content": reply})
    return chatbot_history, "", None, ""


# 清空对话：同时隐藏下载按钮、清空文件路径
def clear_chat(chatbot_history):
    chat_core.clear_context()
    return [], "✅ 已清空全部对话上下文", None, "", gr.update(visible=False)


# 保存记录：返回对话列表、提示文字、File组件、文件路径
def save_chat(chatbot_history):
    if not chatbot_history:
        return chatbot_history, "⚠️ 暂无聊天记录可保存", gr.update(visible=False), "", gr.update(visible=False)
    save_path, save_name = get_download_file_path()
    lines = [
        f"=== AI聊天记录 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===",
        f"总对话轮次：{len(chatbot_history) // 2}",
        "-" * 60
    ]
    for i in range(0, len(chatbot_history), 2):
        if i + 1 >= len(chatbot_history):
            break
        user = get_chat_msg(chatbot_history[i], "user")
        ai = get_chat_msg(chatbot_history[i + 1], "ai")
        lines.append(f"你：{user}")
        lines.append(f"AI：{ai}")
        lines.append("-" * 60)
    try:
        with open(save_path, "w", encoding="utf-8-sig") as f:
            f.write("\n".join(lines))
        tip = "✅ 保存成功！点击下方【📥 下载聊天记录】按钮下载文件"
        file_obj = gr.File(value=save_path, label=f"记录文件 {save_name}", visible=True)
        return chatbot_history, tip, file_obj, save_path, gr.update(visible=True)
    except Exception as err:
        return chatbot_history, f"❌ 保存失败：{str(err)}", gr.update(visible=False), "", gr.update(visible=False)


def import_chat(file):
    if not file:
        return [], "⚠️ 未选择导入文件", None, ""
    content = None
    for enc in ["utf-8-sig", "utf-8", "gbk", "gb2312"]:
        try:
            with open(file.name, "r", encoding=enc) as f:
                content = f.read()
            break
        except:
            continue
    if not content:
        return [], "❌ 文件编码无法识别", None, ""
    new_history = []
    temp_user = None
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("你："):
            temp_user = line.replace("你：", "")
        elif line.startswith("AI：") and temp_user:
            ai_text = line.replace("AI：", "")
            new_history.append({"role": "user", "content": temp_user})
            new_history.append({"role": "assistant", "content": ai_text})
            temp_user = None
    chat_core.chat_context = new_history.copy()
    return new_history, f"✅ 导入完成，共{len(new_history) // 2}轮对话", None, ""


def count_input(text):
    return f"输入字数：{len(text.strip())} 字符"


def clear_input():
    return "", "", ""


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return f"局域网IP：{ip}\n访问地址 http://{ip}:7860"
    except:
        return "获取IP失败，服务器执行ifconfig查看"


# ===================== 界面启动 =====================
demo = gr.Blocks()
demo.theme = gr.themes.Monochrome()

with demo:
    # 全局样式，用来隐藏设置按钮和底部footer
    gr.HTML("""
    <style>
        footer {display: none !important;}
        .settings-button {display: none !important;}
        button[aria-label="Settings"] {display: none !important;}
        [data-testid="settings-button"] {display: none !important;}
    </style>
    """)

    with gr.Tabs():
        # 1. 🏠 首页
        with gr.TabItem("🏠 首页"):
            gr.Markdown("""
<div style="padding:24px;border-radius:12px;background:#e8f4ff;border:1px solid #d0e6f9;margin-bottom:20px;text-align:center;">
<h1 style="margin:0 0 8px;font-size:28px;color:#0f172a;">🤖 AI对话助手（图文版）</h1>
<p style="color:#334155;margin:0;">欢迎使用智途AI对话助手</p>
<p style="margin-top:14px;font-size:15px;color:#475569;">切换上方标签前往聊天或查看详细介绍</p>
</div>
""")

        # 2. 💬 图文聊天
        with gr.TabItem("💬 图文聊天"):
            chatbot = gr.Chatbot(label="聊天记录", height=550, render_markdown=True)
            status = gr.Textbox(label="状态提示", interactive=False, value="就绪")
            count_box = gr.Textbox(label="输入字数", interactive=False, value="输入字数：0 字符")

            download_file = gr.File(label="下载聊天记录", visible=False)
            download_btn = gr.DownloadButton("📥 下载聊天记录", variant="primary", visible=False)
            file_path_store = gr.State(value="")

            with gr.Row():
                user_input = gr.Textbox(label="输入内容", placeholder="写600字记叙文", max_lines=5)
                upload_img = gr.Image(type="filepath", label="上传图片", height=80, sources=["upload"])
                send_btn = gr.Button("发送", variant="primary")
                clear_input_btn = gr.Button("清空输入")
            with gr.Row():
                clear_btn = gr.Button("清空全部对话")
                import_btn = gr.UploadButton("导入历史记录", file_types=[".txt"])
                save_btn = gr.Button("一键保存记录")

            user_input.change(count_input, [user_input], [count_box])
            send_btn.click(chat_fn, [user_input, upload_img, chatbot], [chatbot, user_input, upload_img, status])
            user_input.submit(chat_fn, [user_input, upload_img, chatbot], [chatbot, user_input, upload_img, status])
            clear_input_btn.click(clear_input, outputs=[user_input, upload_img, count_box])
            clear_btn.click(clear_chat, [chatbot], [chatbot, status, download_file, file_path_store, download_btn])
            save_btn.click(save_chat, [chatbot], [chatbot, status, download_file, file_path_store, download_btn])
            import_btn.upload(import_chat, [import_btn], [chatbot, status, download_file, file_path_store])
            download_btn.click(lambda path: path, inputs=[file_path_store], outputs=[download_btn])

        # 3. 📖 介绍
        with gr.TabItem("📖 介绍"):
            gr.Markdown("""
<div style="padding:24px;border-radius:12px;background:#e8f4ff;border:1px solid #d0e6f9;margin-bottom:20px;text-align:center;">
<h1 style="margin:0 0 8px;font-size:28px;color:#0f172a;">📖 平台详细介绍</h1>
<p style="color:#334155;margin:0;">多模态AI平台｜图文交互 · 文稿创作 · 连续对话</p>
</div>

## ✨ 核心能力
- 📝 问答与文案创作
- 🖼️ 图片识别、图文联合提问
- 📖 作文、演讲稿、方案起草
- 🧮 快捷表达式计算
- 💾 聊天记录导入导出

## 👥 适合使用者
- 学生
- 职场人员
- 文字创作者
- 教师
- 自学爱好者与普通用户

## ⚠️ 简要须知
- 请勿频繁重复发送请求
- 上传图片建议≤5MB（PNG/JPG）
- 清空对话会清除全部上下文

""")

# ===================== 启动服务 =====================
if __name__ == "__main__":
    demo.launch(
        server_name="0.0.0.0",
        server_port=7860,
        share=False,
        allowed_paths=[SAVE_DIR, tempfile.gettempdir(), os.getcwd()]
    )