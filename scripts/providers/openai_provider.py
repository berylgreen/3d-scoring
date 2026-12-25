"""
OpenAI Provider 实现
支持 OpenAI 官方 API 以及兼容 OpenAI 协议的第三方服务 (如代理、Ollama)
"""

from typing import Iterator

from openai import OpenAI

from core.base_llm import BaseLLM
from core.logger import logger


class OpenAIProvider(BaseLLM):
    """
    OpenAI API 客户端封装
    
    支持:
    - OpenAI 官方 API
    - 任何兼容 OpenAI 协议的服务 (通过 base_url 指定)
    """

    def __init__(
        self,
        api_key: str | list[str],
        model_name: str,
        base_url: str | None = None
    ):
        """
        初始化 OpenAI Provider（支持多 Key 轮换）
        """
        super().__init__(api_key, model_name, base_url)
        self._current_key_index = 0
        self._exhausted_keys = set()
        self.api_keys = [k for k in self.api_keys if k and k != "YOUR_API_KEY_HERE"]
        if not self.api_keys:
            raise ValueError("没有可用的 OpenAI API Key")
        self.api_key = self.api_keys[0]
        self.client = self._create_client()

    def _create_client(self) -> OpenAI:
        client_kwargs = {
            "api_key": self.api_keys[self._current_key_index],
            "default_headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        }
        if self.base_url:
            client_kwargs["base_url"] = self.base_url
        return OpenAI(**client_kwargs)

    def _switch_to_next_key(self) -> bool:
        self._exhausted_keys.add(self._current_key_index)
        for i in range(len(self.api_keys)):
            if i not in self._exhausted_keys:
                self._current_key_index = i
                self.api_key = self.api_keys[i]
                self.client = self._create_client()
                logger.info(f"  [切换] OpenAI 切换到 API Key #{i + 1}")
                return True
        return False

    def generate(self, prompt: str) -> str:
        """
        简单文本生成
        
        Args:
            prompt: 用户输入
            
        Returns:
            模型响应文本
        """
        # 将 prompt 转换为 chat 格式
        messages = [{"role": "user", "content": prompt}]
        return self.chat(messages)

    def chat(self, messages: list[dict]) -> str:
        """
        多轮对话
        
        Args:
            messages: 对话历史 (OpenAI 格式)
            
        Returns:
            模型响应文本
        """
        try:
            response = self.client.chat.completions.create(
                model=self.model_name,
                messages=messages
            )
            return response.choices[0].message.content or ""
        except Exception as e:
            raise RuntimeError(f"OpenAI API 调用失败: {e}") from e

    def stream_chat(self, messages: list[dict]) -> Iterator[str]:
        """
        流式对话输出
        
        Args:
            messages: 对话历史
            
        Yields:
            逐块生成的文本
        """
        try:
            stream = self.client.chat.completions.create(
                model=self.model_name,
                messages=messages,
                stream=True
            )
            for chunk in stream:
                if chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as e:
            raise RuntimeError(f"OpenAI 流式 API 调用失败: {e}") from e

    def generate_structured(self, prompt: str, schema: dict, files: list = None, system_instruction: str = None) -> dict:
        """
        结构化输出
        """
        import json
        
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
            
        schema_prompt = f"{prompt}\n\n请务必返回合法的 JSON 格式数据，并严格遵循以下 JSON Schema 结构（不要添加任何 Markdown 代码块包裹）：\n{json.dumps(schema, ensure_ascii=False, indent=2)}"
        user_content = [{"type": "text", "text": schema_prompt}]
        
        if files:
            import base64
            import mimetypes
            import os
            img_idx = 0
            for file_item in files:
                if isinstance(file_item, dict):
                    file_path = file_item.get("path")
                    label = file_item.get("display_name") or (os.path.basename(file_path) if file_path else "")
                elif isinstance(file_item, str):
                    file_path = file_item
                    label = os.path.basename(file_path)
                else:
                    file_path = getattr(file_item, 'uri', None)
                    label = getattr(file_item, 'display_name', None) or (os.path.basename(file_path) if file_path else "")
                if not file_path or not os.path.exists(file_path):
                    continue
                mime_type, _ = mimetypes.guess_type(file_path)
                if not mime_type:
                    ext = os.path.splitext(file_path)[1].lower()
                    if ext in ['.jpg', '.jpeg']:
                        mime_type = "image/jpeg"
                    elif ext == '.png':
                        mime_type = "image/png"
                    else:
                        mime_type = "image/jpeg"
                
                if mime_type.startswith("image/"):
                    try:
                        with open(file_path, "rb") as image_file:
                            encoded_string = base64.b64encode(image_file.read()).decode('utf-8')
                        img_idx += 1
                        user_content.append({
                            "type": "text",
                            "text": f"[图片 {img_idx}: {label}]"
                        })
                        user_content.append({
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{encoded_string}"
                            }
                        })
                    except Exception as e:
                        logger.error(f"  [错误] 读取图片失败: {file_path} ({e})")
                else:
                    logger.warning(f"  [警告] 当前配置的 OpenAI 提供商不支持非图片文件直接上传: {file_path}")

        messages.append({"role": "user", "content": user_content})
            
        import time
        import sys
        max_retries = 2
        base_delay = 5
        use_json_object = True
        use_temperature = True
        
        for attempt in range(max_retries + 2):
            try:
                kwargs = {
                    "model": self.model_name,
                    "messages": messages,
                }
                if use_temperature:
                    kwargs["temperature"] = 0
                if use_json_object:
                    kwargs["response_format"] = {"type": "json_object"}
                    
                response = self.client.chat.completions.create(**kwargs)
                content = response.choices[0].message.content or ""
                # 提取 JSON 内容（寻找第一个 { 和最后一个 }）
                start_idx = content.find('{')
                end_idx = content.rfind('}')
                if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
                    content = content[start_idx:end_idx+1]
                
                return json.loads(content)
            except Exception as e:
                error_msg = str(e).lower()
                if use_temperature and "temperature" in error_msg and ("400" in error_msg or "unsupported" in error_msg or "not support" in error_msg or "invalid" in error_msg):
                    logger.warning("  [警告] 当前模型不支持 temperature=0 参数，自动移除该参数后重试...")
                    use_temperature = False
                    continue
                if ("429" in error_msg or "rate limit" in error_msg):
                    if attempt < max_retries:
                        delay = base_delay * (2 ** attempt)
                        logger.info(f"  [重试] 遇到 429 频率限制，等待 {delay} 秒后重试 (第 {attempt + 1}/{max_retries} 次)...")
                        time.sleep(delay)
                        continue
                    elif self._switch_to_next_key():
                        continue
                    else:
                        raise RuntimeError("所有 OpenAI API Key 均已到达频率/配额限额") from e
                elif use_json_object and ("400" in error_msg or "response_format" in error_msg or "not supported" in error_msg):
                    if attempt < max_retries:
                        logger.warning(f"  [警告] API 可能不支持 response_format={{'type': 'json_object'}}，尝试降级为普通文本模式重试...")
                        use_json_object = False
                        continue
                    else:
                        raise RuntimeError(f"OpenAI API 结构化调用失败(尝试降级失败): {e}") from e
                else:
                    raise RuntimeError(f"OpenAI API 结构化调用失败: {e}") from e

    def upload_file(self, file_path: str, display_name: str = None):
        """上传文件（OpenAI Chat 不原生支持文件对象上传，返回路径与标注名供生成时图文交错编码）"""
        import os
        return {"path": file_path, "display_name": display_name or os.path.basename(file_path)}

    def delete_file(self, file_name: str):
        """删除文件（占位符）"""
        pass

