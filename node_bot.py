import asyncio
import re
import base64
import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
import json
import urllib.parse

# 替换成你自己的 Telegram Bot Token
BOT_TOKEN = "8806512438:"

dp = Dispatcher()

# 智能提取国家并改名的辅助函数
def smart_rename_node(node_link, custom_suffix="| 线路定制：@YourName"):
    try:
        old_name = ""
        base_url = ""
        
        # 1. 提取节点的“旧名字”
        if node_link.startswith("vmess://"):
            b64_str = node_link[8:]
            b64_str += "=" * ((4 - len(b64_str) % 4) % 4)
            node_data = json.loads(base64.b64decode(b64_str).decode('utf-8'))
            old_name = node_data.get('ps', '')
        elif any(node_link.startswith(p) for p in ['vless://', 'trojan://', 'ss://']):
            if '#' in node_link:
                parts = node_link.split('#', 1)
                base_url = parts[0]
                old_name = urllib.parse.unquote(parts[1])
            else:
                base_url = node_link

        # 2. 扫描旧名字，提取“国家/地区”关键字
        regions = ["香港", "台湾", "新加坡", "日本", "韩国", "美国", "英国", 
                   "德国", "法国", "加拿大", "芬兰", "荷兰", "俄罗斯", "印度",
                   "HK", "TW", "SG", "JP", "KR", "US", "UK", "DE", "FR"]
        
        extracted_country = "🌍 优质节点" # 默认兜底名称
        
        for region in regions:
            if region in old_name.upper():
                extracted_country = f" {region} "
                break
                
        # 3. 拼装新名字
        new_name = f"{extracted_country} {custom_suffix}".strip()

        # 4. 将新名字打包回链接
        if node_link.startswith("vmess://"):
            node_data['ps'] = new_name
            new_b64 = base64.b64encode(json.dumps(node_data).encode('utf-8')).decode('utf-8')
            return f"vmess://{new_b64}"
        elif any(node_link.startswith(p) for p in ['vless://', 'trojan://', 'ss://']):
            safe_name = urllib.parse.quote(new_name)
            return f"{base_url}#{safe_name}"
        else:
            return node_link
            
    except Exception as e:
        print(f"改名出错: {e}")
        return node_link # 出错时返回原链接以确保节点不丢失

# 辅助函数：抓取并解码订阅链接内容
async def fetch_and_decode_sub(url: str) -> list:
    async with aiohttp.ClientSession() as session:
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            async with session.get(url, headers=headers, timeout=10) as response:
                if response.status != 200:
                    return []
                
                raw_text = await response.text()
                raw_text = raw_text.strip()
                
                try:
                    padding = "=" * ((4 - len(raw_text) % 4) % 4)
                    decoded_bytes = base64.b64decode(raw_text + padding)
                    decoded_text = decoded_bytes.decode('utf-8')
                except Exception:
                    decoded_text = raw_text
                
                lines = [line.strip() for line in decoded_text.splitlines() if line.strip()]
                
                valid_nodes = []
                for line in lines:
                    if re.match(r'^(vmess|vless|ss|ssr|trojan)://', line, re.IGNORECASE):
                        valid_nodes.append(line)
                
                return valid_nodes
        except Exception as e:
            print(f"抓取失败: {e}")
            return []

# 处理 /start 命令
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer("👋 发送给我一个节点订阅链接，我帮你提取前 5 条精选节点！")

# 核心逻辑：拦截包含 http/https 链接的消息
@dp.message(F.text.regexp(r'https?://[^\s]+'))
async def handle_sub_link(message: types.Message):
    url = re.search(r'https?://[^\s]+', message.text).group(0)
    
    processing_msg = await message.reply("⏳ 正在下载并解析订阅包，请稍候...")
    
    nodes = await fetch_and_decode_sub(url)
    
    if not nodes:
        await processing_msg.edit_text("❌ 解析失败，请检查链接是否有效，或者该链接不支持通用 Base64 格式。")
        return
    
    # 切片截取前 5 条
    top_5_nodes = nodes[:5]
    
    # --- 新增的改名逻辑开始 ---
    renamed_nodes = []
    for node in top_5_nodes:
        # 您可以在此处修改 custom_suffix 参数，定制您专属的后缀名
        new_link = smart_rename_node(node, custom_suffix="| 线路定制：@YourName")
        renamed_nodes.append(new_link)
    top_5_nodes = renamed_nodes
    # --- 新增的改名逻辑结束 ---
    
    reply_text = f"✅ <b>成功提取前 {len(top_5_nodes)} 条节点：</b>\n\n"
    
    for i, node in enumerate(top_5_nodes, 1):
        reply_text += f"<code>{node}</code>\n\n"
        
    reply_text += f"<i>(原订阅共包含 {len(nodes)} 条节点，已舍弃剩余节点)</i>"
    
    await processing_msg.edit_text(reply_text, parse_mode="HTML")

# 启动 Bot
async def main():
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    print("🚀 提取节点 Bot 已启动！")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
