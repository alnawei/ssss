import asyncio
import re
import base64
import aiohttp
import json
import urllib.parse
import os
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import CommandStart
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import FSInputFile

# ================= 配置区 =================
# 替换成你自己的 Telegram Bot Token
BOT_TOKEN = "8806512438:AAE2NMT5HBhHYC9tBC6DS25AOHAuxrmNWjk"
# 你想要的节点后缀名
CUSTOM_SUFFIX = "| 线路定制：@"
# ==========================================
# 你的完美代理，绝不暴露主服务器 IP
CF_WORKER_URL = "https://shrill-glade-689f.tek0024.workers.dev" 
CF_WORKER_TOKEN = "dingzhi_666888" 
# ==========================================

dp = Dispatcher()

# 智能提取国家并改名的辅助函数
def smart_rename_node(node_link, custom_suffix):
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
            if region.upper() in old_name.upper():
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
        return node_link # 出错时返回原链接，防止节点丢失

# 抓取并解码订阅链接内容
async def fetch_and_decode_sub(url: str) -> list:
    # 拼装交给 CF 的链接
    safe_target_url = urllib.parse.quote(url, safe='')
    proxy_url = f"{CF_WORKER_URL}/?url={safe_target_url}&token={CF_WORKER_TOKEN}"

    connector = aiohttp.TCPConnector(limit_per_host=5)
    async with aiohttp.ClientSession(connector=connector) as session:
        try:
            # 去请求 Cloudflare
            async with session.get(proxy_url, timeout=15) as response:
                if response.status != 200:
                    return []
                
                # 读取返回的节点文本
                raw_text = await response.text()
                raw_text = raw_text[:500000].strip() 
                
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
            print(f"代理抓取失败: {e}")
            return []

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer("👋 发送给我一个节点订阅链接，我帮你提取前 5 条预览，并生成完整节点的 txt 导入文件！")

@dp.message(F.text.regexp(r'https?://[^\s]+'))
async def handle_sub_link(message: types.Message):
    url = re.search(r'https?://[^\s]+', message.text).group(0)
    
    processing_msg = await message.reply("⏳ 正在下载并解析订阅包，请稍候...")
    
    # 1. 获取所有节点
    nodes = await fetch_and_decode_sub(url)
    
    if not nodes:
        await processing_msg.edit_text("❌ 解析失败，请检查链接是否有效，或者该链接不支持通用 Base64 格式。")
        return
    
    # 2. 将所有节点进行改名处理
    renamed_all_nodes = [smart_rename_node(node, CUSTOM_SUFFIX) for node in nodes]
    
    # 3. 定义临时文件路径
    file_path = f"my_sub_{message.from_user.id}.txt"
    
    try:
        # 4. 将【所有】改好名的节点写入 txt 文件
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("\n".join(renamed_all_nodes))
        
        # 5. 智能拼装 Caption 文案，防止触发 Telegram 的 1024 字符限制
        caption_text = f"✅ <b>节点预览：（可直接点击复制单个节点导入）</b>\n\n"
        shown_count = 0
        
        for node in renamed_all_nodes:
            # 预判：如果加上这条节点会超过 900 字符 (留余量给底部提示)，就不再往下加了
            if len(caption_text) + len(node) < 900 and shown_count < 5:
                caption_text += f"<code>{node}</code>\n\n"
                shown_count += 1
            elif shown_count >= 5:
                break  # 达到 5 条上限，停止
            else:
                break  # 达到长度上限，停止
                
        caption_text += f"<i>(原订阅共 {len(nodes)} 条节点，完整内容请查看本文档 👆)</i>"
        
        # 6. 发送带有预览文本的文件 (同一个气泡)
        await message.reply_document(
            FSInputFile(file_path, filename="my_sub.txt"), 
            caption=caption_text,
            parse_mode="HTML"
        )
        
        # 7. 删掉原先“正在处理...”的过渡消息，保持屏幕整洁
        await processing_msg.delete()
        
    except Exception as e:
        await processing_msg.edit_text(f"⚠️ 生成或发送文件时出现问题: {e}")
        
    finally:
        # 8. 安全清理临时文件
        if os.path.exists(file_path):
            os.remove(file_path)

async def main():
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    print("🚀 纯净版文件生成 Bot 已启动！")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
