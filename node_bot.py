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
BOT_TOKEN = "8806512438:AAE2NMT5HBhHYC9tBC6DS25AOHAuxrmNWjk"

dp = Dispatcher()

# 定义一个辅助函数：抓取并解码订阅链接内容
async def fetch_and_decode_sub(url: str) -> list:
    async with aiohttp.ClientSession() as session:
        try:
            # 伪装成浏览器去抓取，防止被网站拦截
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
            async with session.get(url, headers=headers, timeout=10) as response:
                if response.status != 200:
                    return []
                
                raw_text = await response.text()
                raw_text = raw_text.strip()
                
                # 尝试进行 Base64 解码 (订阅链接通常是 Base64)
                try:
                    # 补齐 Base64 缺少的 "=" 填充符，防止解码报错
                    padding = "=" * ((4 - len(raw_text) % 4) % 4)
                    decoded_bytes = base64.b64decode(raw_text + padding)
                    decoded_text = decoded_bytes.decode('utf-8')
                except Exception:
                    # 如果解码失败，说明它可能原本就是明文，直接使用
                    decoded_text = raw_text
                
                # 按换行符分割，过滤空行，并只保留合法的节点协议格式
                lines = [line.strip() for line in decoded_text.splitlines() if line.strip()]
                
                valid_nodes = []
                for line in lines:
                    # 匹配常见的节点协议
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
    # 从消息中提取出链接
    url = re.search(r'https?://[^\s]+', message.text).group(0)
    
    # 给用户发个“正在处理”的提示，防止网络慢时用户以为 Bot 卡了
    processing_msg = await message.reply("⏳ 正在下载并解析订阅包，请稍候...")
    
    # 调用抓取函数
    nodes = await fetch_and_decode_sub(url)
    
    if not nodes:
        await processing_msg.edit_text("❌ 解析失败，请检查链接是否有效，或者该链接不支持通用 Base64 格式。")
        return
    
    # 核心：切片截取前 5 条
    top_5_nodes = nodes[:5]
    
    # 拼装返回的文案
    reply_text = f"✅ <b>成功提取前 {len(top_5_nodes)} 条节点：</b>\n\n"
    
    # 遍历这 5 条节点，给它们加上 Markdown/HTML 代码块格式，方便你一键复制
    for i, node in enumerate(top_5_nodes, 1):
        reply_text += f"<code>{node}</code>\n\n"
        
    reply_text += f"<i>(原订阅共包含 {len(nodes)} 条节点，已舍弃剩余节点)</i>"
    
    # 修改刚才那个“正在处理”的消息，展示最终结果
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
