from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import time
import cv2
import requests


class DouyinHybridExtractor:

    def __init__(
        self,
        ocr_url: str = "http://192.168.7.238:8981/ocrfile",
        llm_url: str = "http://192.168.7.204:11434/v1/chat/completions",
        model_name: str = "qwen2.5:7b",
    ):
        self.ocr_url = ocr_url
        self.llm_url = llm_url
        self.model_name = model_name

    # ==================== 1. 长图切片与远程 OCR ====================
    def _slice_image(self, img_path: str):
        """按宽度比例切分长图并编码为 JPEG 字节流"""
        img = cv2.imread(img_path)
        if img is None:
            raise ValueError(f"无法读取图片: {img_path}")
        h, w, _ = img.shape

        slice_h = int(w * 1.8)
        overlap = 240

        slices = []
        y = 0
        while y < h:
            end_y = min(y + slice_h, h)
            crop = img[y:end_y, 0:w]
            _, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
            slices.append((y, buf.tobytes()))
            if end_y == h:
                break
            y += slice_h - overlap
        return slices, w

    def _post_slice(self, slice_item):
        """发送单张切片到远端 OCR 服务并还原全局坐标"""
        y_offset, img_bytes = slice_item
        files = {"source_file": ("slice.jpg", img_bytes, "image/jpeg")}
        resp = requests.post(self.ocr_url, files=files, timeout=15)
        resp.raise_for_status()
        res_list = resp.json()

        parsed = []
        for item in res_list:
            text = item.get("text", "").strip()
            conf = item.get("confidence", 0.0)
            rect = item.get("rectangle", [])
            center = item.get("result", [])
            if not text or conf < 0.55 or len(rect) < 4:
                continue

            xs = [p[0] for p in rect]
            ys = [p[1] for p in rect]
            x_min, x_max = min(xs), max(xs)
            y_min, y_max = min(ys) + y_offset, max(ys) + y_offset
            cx = center[0] if len(center) == 2 else (x_min + x_max) / 2
            cy = (center[1] + y_offset) if len(center) == 2 else (y_min + y_max) / 2

            parsed.append(
                {
                    "text": text,
                    "conf": conf,
                    "x_min": x_min,
                    "x_max": x_max,
                    "x_center": cx,
                    "y_min": y_min,
                    "y_max": y_max,
                    "y_center": cy,
                    "height": y_max - y_min,
                }
            )
        return parsed

    def recognize_long_image(self, img_path: str):
        """并发识别长图并去重重叠区域"""
        slices, img_w = self._slice_image(img_path)
        all_boxes = []

        with ThreadPoolExecutor(max_workers=min(4, len(slices))) as pool:
            for boxes in pool.map(self._post_slice, slices):
                all_boxes.extend(boxes)

        all_boxes.sort(key=lambda b: (b["y_center"], b["x_min"]))
        deduped = []
        for b in all_boxes:
            is_dup = False
            for existing in deduped[-15:]:
                if (
                    abs(b["y_center"] - existing["y_center"]) < 18
                    and abs(b["x_min"] - existing["x_min"]) < 30
                ):
                    if b["conf"] > existing["conf"]:
                        existing.update(b)
                    is_dup = True
                    break
            if not is_dup:
                deduped.append(b)
        return deduped, img_w

    # ==================== 2. 空间坐标还原 + 多行标题预合并 + 噪声过滤 ====================
    def boxes_to_clean_layout(self, boxes: list, img_w: int) -> str:
        """1. 过滤日历、时间等无用噪声，压缩 Input Token

        2. 将左对齐且紧密折行的标题段落预合并为同一行，防止漏掉后半截标题
        """
        if not boxes:
            return ""

        filtered = []
        for b in boxes:
            txt = b["text"]
            if b["y_center"] < 350:
                continue
            if re.match(
                r"^(周[一二三四五六日]|明日|\d{1,2}/\d{1,2}|最早可约|可约|不可约|日期|可约日历|使用流程>?)$",
                txt,
            ):
                continue
            filtered.append(b)

        if not filtered:
            return ""

        filtered.sort(key=lambda b: (b["y_center"], b["x_min"]))

        # 按 Y 轴聚合成视觉水平行
        raw_lines = []
        curr_line = [filtered[0]]
        for b in filtered[1:]:
            if abs(b["y_center"] - curr_line[0]["y_center"]) < 18:
                curr_line.append(b)
            else:
                curr_line.sort(key=lambda x: x["x_min"])
                raw_lines.append(curr_line)
                curr_line = [b]
        if curr_line:
            curr_line.sort(key=lambda x: x["x_min"])
            raw_lines.append(curr_line)

        # 将连续折行的全宽正文（如多行套餐标题）合并成一行
        merged_texts = []
        i = 0
        while i < len(raw_lines):
            line_boxes = raw_lines[i]
            if len(line_boxes) == 1 and line_boxes[0]["x_min"] < 90:
                base = line_boxes[0]
                para_text = base["text"]
                last_y_max = base["y_max"]
                ref_h = base["height"]

                is_anchor = bool(
                    re.search(
                        r"^[¥￥]|秒杀价|直降|共减|共省|预计省|周销量|人逛过|回头客|评价提到|无房必赔|服务|须知|适用门店|套餐详情|房型\d+选\d+|包含\d+项权益",
                        para_text,
                    )
                )

                j = i + 1
                while not is_anchor and j < len(raw_lines):
                    next_boxes = raw_lines[j]
                    if len(next_boxes) != 1:
                        break
                    nb = next_boxes[0]
                    if re.search(
                        r"周销量|\d+\+?人逛过|回头客|评价提到|放心住|心动理由|无房必赔|服务|须知|适用门店|套餐详情|房型\d+选\d+|包含\d+项权益",
                        nb["text"],
                    ):
                        break
                    if (
                        abs(nb["x_min"] - base["x_min"]) < 25
                        and (nb["y_min"] - last_y_max) < ref_h * 0.75
                        and (ref_h * 0.7 <= nb["height"] <= ref_h * 1.3)
                    ):
                        para_text += nb["text"]
                        last_y_max = nb["y_max"]
                        j += 1
                    else:
                        break

                para_text = re.sub(
                    r"(通兑|可享|可用)1([\u4e00-\u9fa5])", r"\1丨\2", para_text
                )
                merged_texts.append(para_text)
                i = j
            else:
                merged_texts.append(" | ".join(x["text"] for x in line_boxes))
                i += 1

        return "\n".join(merged_texts)

    # ==================== 3. 调用远程 Ubuntu Ollama 提取（含互斥去重） ====================
    def extract_with_local_llm(self, layout_text: str) -> dict:
        prompt = f"""任务：从下方【OCR文本】中提取酒店套餐信息，严格按【输出格式】返回合法JSON，严禁照抄格式说明文字。

【提取要求】
1. package_name：提取完整的套餐标题（包含【】、★、通兑城市等所有字符，不含下方评价/销量标签）。
2. hotel_name：具体酒店名称。
3. current_price：优惠后到手价数字（剥离粘连的晚数）。
4. original_price：划线原价数字（模糊或粘连不清时填 null）。
5. discount_amount：优惠/立减/共省/预计省的金额数字（无则填 0）。
6. sales：销量或回头客文本（如 "已售100+" 或 "回头客590"，把误识的"日售"改为"已售"）。
7. notice：预约须知正文（仅保留须知内容，去掉开头的"须知"二字，不要包含适用门店）。
8. room_info.rule：房型规则（如 "房型2选1·共2晚"，去掉前面杂字）。
9. dining_info：仅包含餐饮类权益分组（如早餐、正餐、晚餐、下午茶、迷你吧），summary 填 "包含X项权益"。
10. enjoy_info：其他非餐饮类权益分组（如可拆分、温泉、乐园、旅拍、网球），summary 填 "包含X项权益"。
⚠️ 严格互斥：同一条权益（如"可拆分"）只能放入 dining_info 或 enjoy_info 其中之一，严禁重复出现在两边！

【输出格式】
{{
  "package_name": "string",
  "hotel_name": "string",
  "current_price": 0,
  "original_price": null,
  "discount_amount": 0,
  "sales": "string",
  "notice": "string",
  "room_info": {{
    "rule": "string",
    "nights": 0,
    "options": [{{"name": "string", "spec": "string"}}]
  }},
  "has_breakfast": true,
  "dining_info": {{
    "summary": "string",
    "items": ["string"]
  }},
  "enjoy_info": [
    {{
      "summary": "string",
      "items": ["string"]
    }}
  ]
}}

【OCR文本】
{layout_text}"""

        payload = {
            "model": self.model_name,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "options": {
                "num_ctx": 2048,
                "num_predict": 512,
            },
        }

        resp = requests.post(self.llm_url, json=payload, timeout=60)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]

        m_json = re.search(r"\{.*\}", content, re.S)
        if not m_json:
            raise ValueError(f"模型未返回有效JSON: {content}")
        data = json.loads(m_json.group(0))

        # 1. 确定性数学校验与折扣补算
        curr = data.get("current_price")
        disc = data.get("discount_amount") or 0
        orig = data.get("original_price")

        if curr is not None and disc > 0:
            calc_orig = round(float(curr) + float(disc), 2)
            if orig is None or float(orig) <= float(curr):
                data["original_price"] = calc_orig
                orig = calc_orig

        if curr is not None and orig is not None and float(orig) > 0:
            data["discount_rate"] = round((float(curr) / float(orig)) * 10, 1)
        else:
            data["discount_rate"] = None

        # 2. 房型名称与规则后处理清洗
        room_info = data.get("room_info") or {}
        if room_info.get("rule"):
            m_r = re.search(r"(房型\d+选\d+.*|可用房型.*)", room_info["rule"])
            if m_r:
                room_info["rule"] = m_r.group(1).strip()
        for opt in room_info.get("options") or []:
            if opt.get("name"):
                opt["name"] = opt["name"].rstrip(">》 ").strip()

        # 3. 修复 notice（是否可分次预约）：截断换行与后续无关标签
        if data.get("notice"):
            clean_notice = data["notice"].split("\n")[0]
            clean_notice = re.split(
                r"适用门店|服务|使用流程|酒店|民宿|度假村", clean_notice
            )[0]
            clean_notice = re.sub(r"^须知[:：\s]*", "", clean_notice).strip()
            data["notice"] = clean_notice

        # 4. 【核心修复】dining_info 与 enjoy_info 互斥去重，并重新按实际条数生成 summary
        dining_info = data.get("dining_info") or {}
        d_items = [x.strip() for x in (dining_info.get("items") or []) if x.strip()]

        enjoy_list = data.get("enjoy_info") or []
        if isinstance(enjoy_list, dict):
            enjoy_list = [enjoy_list]
            data["enjoy_info"] = enjoy_list

        # 收集所有 enjoy 项，用于交叉去重
        all_enjoy_items = set()
        for grp in enjoy_list:
            for x in grp.get("items") or []:
                all_enjoy_items.add(x.strip())

        # 若某项同时出现在 dining 和 enjoy 中（如“可拆分”），从 dining 中剔除（除非明显含餐饮词）
        dining_kw = r"早|餐|饮|食|吧|Mini\s*Bar|水果|宵夜|茶|酒"
        cleaned_d_items = []
        for item in d_items:
            if item in all_enjoy_items and not re.search(dining_kw, item, re.I):
                continue
            if item not in cleaned_d_items:
                cleaned_d_items.append(item)
        dining_info["items"] = cleaned_d_items
        if cleaned_d_items:
            dining_info["summary"] = f"包含{len(cleaned_d_items)}项权益"
        else:
            dining_info["summary"] = None

        # 反向去重：如果餐饮项误混入了 enjoy_list，也从 enjoy_list 中剔除
        d_set = set(cleaned_d_items)
        for grp in enjoy_list:
            cleaned_e_items = []
            for x in grp.get("items") or []:
                xs = x.strip()
                if xs and xs not in d_set and xs not in cleaned_e_items:
                    cleaned_e_items.append(xs)
            grp["items"] = cleaned_e_items
            if cleaned_e_items:
                grp["summary"] = f"包含{len(cleaned_e_items)}项权益"
            else:
                grp["summary"] = None

        # 5. 【确定性兜底】重新计算 has_breakfast（是否含早），不依赖大模型是否漏输出该字段
        d_items = (data.get("dining_info") or {}).get("items") or []
        pkg_name = data.get("package_name") or ""
        check_text = f"{pkg_name} {' '.join(d_items)}"

        if re.search(r"不含早|无早", check_text):
            data["has_breakfast"] = False
        elif re.search(r"早餐|双早|单早|含早|\+\d*早", check_text):
            data["has_breakfast"] = True
        else:
            data["has_breakfast"] = bool(data.get("has_breakfast", False))

        # 6. 顺便修复套餐名称中竖线“丨”被误识为小写字母“l”或数字“1”的问题
        if data.get("package_name"):
            pkg = data["package_name"]
            pkg = re.sub(r"([\u4e00-\u9fa5])l(\d+晚|\+|[\u4e00-\u9fa5])", r"\1丨\2", pkg)
            pkg = re.sub(r"(通兑|可享|可用)1([\u4e00-\u9fa5])", r"\1丨\2", pkg)
            data["package_name"] = pkg

        return data

    # ==================== 4. 映射为 jiudian.xlsx 12 列格式 ====================
    def format_for_excel_row(self, data: dict) -> dict:
        room_info = data.get("room_info") or {}
        options = room_info.get("options") or []
        room_names = "\n".join(opt.get("name", "") for opt in options)
        nights = room_info.get("nights")
        nights_str = f"{nights}间夜" if nights else ""

        content_lines = ["住："]
        if room_info.get("rule"):
            content_lines.append(room_info["rule"])
        for opt in options:
            if opt.get("name"):
                content_lines.append(opt["name"])

        dining_info = data.get("dining_info") or {}
        if dining_info.get("items"):
            summary = dining_info.get("summary") or ""
            content_lines.append(f"餐：{summary}")
            content_lines.extend(dining_info["items"])

        enjoy_list = data.get("enjoy_info") or []
        if isinstance(enjoy_list, dict):
            enjoy_list = [enjoy_list]
        for grp in enjoy_list:
            items = grp.get("items") or []
            if items:
                summary = grp.get("summary") or ""
                content_lines.append(f"享：{summary}")
                content_lines.extend(items)

        return {
            "酒店名称": data.get("hotel_name"),
            "产品名称": data.get("package_name"),
            "房型名称": room_names,
            "间夜": nights_str,
            "是否可分次预约": data.get("notice"),
            "是否含早": "是" if data.get("has_breakfast") else "否",
            "划线价": data.get("original_price"),
            "优惠金额": data.get("discount_amount"),
            "优惠折扣": data.get("discount_rate"),
            "优惠后金额": data.get("current_price"),
            "销量": data.get("sales"),
            "套餐内容": "\n".join(content_lines),
        }

    def process_image(self, img_path: str):
        t0 = time.time()
        boxes, width = self.recognize_long_image(img_path)
        t_ocr = time.time() - t0

        clean_text = self.boxes_to_clean_layout(boxes, width)

        t1 = time.time()
        structured_data = self.extract_with_local_llm(clean_text)
        t_llm = time.time() - t1

        excel_row = self.format_for_excel_row(structured_data)
        print(
            f"[{os.path.basename(img_path)}] 耗时统计 -> 远程OCR: {t_ocr:.2f}s | 远程GPU LLM({self.model_name}): {t_llm:.2f}s"
        )
        return structured_data, excel_row


if __name__ == "__main__":
    extractor = DouyinHybridExtractor(
        ocr_url="http://192.168.7.238:8981/ocrfile",
        llm_url="http://192.168.7.204:11434/v1/chat/completions",
        model_name="qwen2.5:7b",
    )

    test_images = [
        # "/Users/wwf/work/AIB/项目/直客通/20261207/广州圣丰雅高索菲特大酒店/2.png",
        "/Users/wwf/work/AIB/项目/直客通/20261207/千岛湖明豪国际度假酒店/4.png",
    ]

    for img_path in test_images:
        if not os.path.exists(img_path):
            print(f"文件不存在: {img_path}")
            continue

        raw_json, excel_row = extractor.process_image(img_path)

        print("\n=== 1. 结构化提取结果 ===")
        print(json.dumps(raw_json, ensure_ascii=False, indent=2))

        print("\n=== 2. 对应 Excel 表格 12 列预览 ===")
        print(json.dumps(excel_row, ensure_ascii=False, indent=2))
        print("-" * 60)
