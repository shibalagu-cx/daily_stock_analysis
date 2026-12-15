# -*- coding: utf-8 -*-
"""
Wechat 发送提醒服务

职责：
1. 通过企业微信 Webhook 发送文本消息
2. 通过企业微信 Webhook 发送图片消息
"""
import logging
import base64
import hashlib
import requests
import time
import uuid
from typing import Optional

from src.config import Config
from src.formatters import chunk_content_by_sentences, strip_hidden_markdown_metadata, split_stock_report_sections


logger = logging.getLogger(__name__)


# WeChat Work image msgtype limit ~2MB (base64 payload)
WECHAT_IMAGE_MAX_BYTES = 2 * 1024 * 1024

class WechatSender:
    
    def __init__(self, config: Config):
        """
        初始化企业微信配置

        Args:
            config: 配置对象
        """
        self._wechat_url = config.wechat_webhook_url
        self._wechat_max_bytes = getattr(config, 'wechat_max_bytes', 4000)
        self._wechat_msg_type = getattr(config, 'wechat_msg_type', 'markdown')
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)
        
    def send_to_wechat(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        推送消息到企业微信机器人
        
        企业微信 Webhook 消息格式：
        支持 markdown 类型以及 text 类型, markdown 类型在微信中无法展示，可以使用 text 类型,
        markdown 类型会解析 markdown 格式,text 类型会直接发送纯文本。

        markdown 类型示例：
        {
            "msgtype": "markdown",
            "markdown": {
                "content": "## 标题\n\n内容"
            }
        }
        
        text 类型示例：
        {
            "msgtype": "text",
            "text": {
                "content": "内容"
            }
        }

        注意：企业微信 Markdown 限制 4096 字节（非字符）, Text 类型限制 2048 字节，超长内容会自动分批发送
        可通过环境变量 WECHAT_MAX_BYTES 调整限制值
        
        Args:
            content: Markdown 格式的消息内容
            
        Returns:
            是否发送成功
        """
        if not self._wechat_url:
            logger.warning("WeChat Work Webhook not configured, skipping notification")
            return False
        
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        if not sanitized_content:
            logger.warning("WeChat Work message content is empty, skipping notification")
            return False

        # 根据消息类型动态限制上限，避免 text 类型超过企业微信 2048 字节限制
        if self._wechat_msg_type == 'text':
            max_bytes = min(self._wechat_max_bytes, 2000)  # 预留一定字节给系统/分页标记
        else:
            max_bytes = min(self._wechat_max_bytes, 4096)

        # A stock is a hard delivery boundary, even when two stocks would fit.
        sections = split_stock_report_sections(sanitized_content)
        if sections:
            batch_id = uuid.uuid4().hex
            logger.info("WeChat Work stock batch started batch_id=%s stocks=%d", batch_id, len(sections))
            all_ok = True
            for index, (heading, section) in enumerate(sections):
                try:
                    chunks = chunk_content_by_sentences(section, max_bytes, continuation_heading=heading)
                except ValueError:
                    accepted = self._send_report_file(section, timeout_seconds=timeout_seconds)
                else:
                    if len(chunks) == 1:
                        chunks[0] += "\n\n📄 1/1"
                    try:
                        accepted = self._send_wechat_pages(chunks, timeout_seconds=timeout_seconds)
                    except Exception as exc:
                        logger.error("WeChat Work stock delivery failed error_type=%s", type(exc).__name__)
                        accepted = False
                all_ok = accepted and all_ok
                if index + 1 < len(sections):
                    time.sleep(1)
            logger.info("WeChat Work stock batch finished batch_id=%s status=%s",
                        batch_id, "accepted" if all_ok else "incomplete")
            return all_ok

        # 检查字节长度，超长则分批发送
        content_bytes = len(sanitized_content.encode('utf-8'))
        if content_bytes > max_bytes:
            logger.info(f"Message exceeds limit ({content_bytes} bytes/{len(content)} chars), sending in chunks")
            return self._send_wechat_chunked(sanitized_content, max_bytes, timeout_seconds=timeout_seconds)
        
        try:
            return self._send_wechat_pages([sanitized_content], timeout_seconds=timeout_seconds)
        except Exception as e:
            logger.error(f"Failed to send WeChat Work message: {e}")
            return False

    def _send_wechat_image(self, image_bytes: bytes) -> bool:
        """Send image via WeChat Work webhook msgtype image (Issue #289)."""
        if not self._wechat_url:
            return False
        if len(image_bytes) > WECHAT_IMAGE_MAX_BYTES:
            logger.warning(
                "WeChat Work image exceeds limit (%d > %d bytes); refusing to send, caller should fall back to text",
                len(image_bytes), WECHAT_IMAGE_MAX_BYTES,
            )
            return False
        try:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            md5_hash = hashlib.md5(image_bytes).hexdigest()
            payload = {
                "msgtype": "image",
                "image": {"base64": b64, "md5": md5_hash},
            }
            response = requests.post(
                self._wechat_url, json=payload, timeout=30, verify=self._webhook_verify_ssl
            )
            if response.status_code == 200:
                result = response.json()
                if result.get("errcode") == 0:
                    logger.info("WeChat Work image sent successfully")
                    return True
                logger.error("WeChat Work image send failed: %s", result.get("errmsg", ""))
            else:
                logger.error("WeChat Work request failed: HTTP %s", response.status_code)
            return False
        except Exception as e:
            logger.error("WeChat Work image send error: %s", e)
            return False
    
    def _send_wechat_message(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """发送企业微信消息"""
        payload = self._gen_wechat_payload(content)
        
        response = requests.post(
            self._wechat_url,
            json=payload,
            timeout=timeout_seconds or 10,
            verify=self._webhook_verify_ssl
        )
        
        if response.status_code == 200:
            result = response.json()
            if result.get('errcode') == 0:
                logger.info("WeChat Work message sent successfully")
                return True
            else:
                logger.error(f"WeChat Work returned error: {result}")
                return False
        else:
            logger.error(f"WeChat Work request failed: {response.status_code}")
            return False
        
    def _send_wechat_chunked(self, content: str, max_bytes: int, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        分批发送长消息到企业微信
        
        按股票分析块（以 --- 或 ### 分隔）智能分割，确保每批不超过限制
        
        Args:
            content: 完整消息内容
            max_bytes: 单条消息最大字节数
            
        Returns:
            是否全部发送成功
        """
        try:
            chunks = chunk_content_by_sentences(content, max_bytes)
        except ValueError:
            return self._send_report_file(content, timeout_seconds=timeout_seconds)
        return self._send_wechat_pages(chunks, timeout_seconds=timeout_seconds)

    def _send_wechat_pages(self, chunks, *, timeout_seconds=None) -> bool:
        """Trace each attempt without logging report text or retrying uncertain sends."""
        delivery_id = uuid.uuid4().hex[:12]
        report_id = hashlib.sha256("".join(chunks).encode("utf-8")).hexdigest()[:16]
        total_chunks = len(chunks)
        logger.info("WeChat Work delivery started delivery_id=%s report_id=%s pages=%d",
                    delivery_id, report_id, total_chunks)
        success_count = 0
        for i, chunk in enumerate(chunks):
            status = "failed"
            try:
                if self._send_wechat_message(chunk, timeout_seconds=timeout_seconds):
                    success_count += 1
                    status = "accepted"
            except requests.RequestException:
                status = "unknown_transport"
            except Exception as exc:
                logger.error("WeChat Work page failed error_type=%s", type(exc).__name__)
            log = logger.info if status == "accepted" else logger.error
            payload = chunk.encode("utf-8")
            log("WeChat Work delivery page status=%s delivery_id=%s report_id=%s page=%d/%d bytes=%d sha256=%s",
                status, delivery_id, report_id, i + 1, total_chunks, len(payload), hashlib.sha256(payload).hexdigest())
            if i < total_chunks - 1:
                time.sleep(1)
        return success_count == len(chunks)

    def _send_report_file(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """Preserve a sentence larger than the transport limit as a UTF-8 file."""
        from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

        url = urlsplit(self._wechat_url)
        query = dict(parse_qsl(url.query))
        query["type"] = "file"
        upload_url = urlunsplit((url.scheme, url.netloc, url.path.rsplit("/", 1)[0] + "/upload_media",
                                 urlencode(query), ""))
        try:
            response = requests.post(
                upload_url, files={"media": ("stock-report.txt", content.encode("utf-8"), "text/plain")},
                timeout=timeout_seconds or 10, verify=self._webhook_verify_ssl,
            )
            response.raise_for_status()
            result = response.json()
            if result.get("errcode") != 0 or not result.get("media_id"):
                logger.error("WeChat Work report attachment status=failed stage=upload")
                return False
            response = requests.post(
                self._wechat_url, json={"msgtype": "file", "file": {"media_id": result["media_id"]}},
                timeout=timeout_seconds or 10, verify=self._webhook_verify_ssl,
            )
            accepted = response.status_code == 200 and response.json().get("errcode") == 0
            logger.info("WeChat Work report attachment status=%s", "accepted" if accepted else "failed")
            return accepted
        except (requests.RequestException, ValueError):
            logger.error("WeChat Work report attachment failed")
            return False

    def _gen_wechat_payload(self, content: str) -> dict:
        """生成企业微信消息 payload"""
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        if self._wechat_msg_type == 'text':
            return {
                "msgtype": "text",
                "text": {
                    "content": sanitized_content
                }
            }
        else:
            return {
                "msgtype": "markdown",
                "markdown": {
                    "content": sanitized_content
                }
            }
