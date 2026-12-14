import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import datetime
import json
import os
import re
import time
import cv2
import openpyxl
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

    # ==================== 5. 批量处理文件夹并写入 jiudian.xlsx ====================
    EXCEL_COLUMNS = [
        "批次",
        "抓取时间",
        "酒店名称",
        "平台分类",
        "产品分类",
        "产品名称",
        "房型名称",
        "间夜",
        "是否可分次预约",
        "是否含早",
        "划线价",
        "优惠金额",
        "优惠折扣",
        "优惠后金额",
        "销量",
        "套餐内容",
        "图片路径",
    ]

    @staticmethod
    def _natural_sort_key(path: str):
        parts = re.split(r"(\d+)", path)
        return [int(p) if p.isdigit() else p.lower() for p in parts]

    @staticmethod
    def _parse_batch_date(batch_name: str):
        try:
            return datetime.strptime(batch_name, "%Y%m%d")
        except ValueError:
            return batch_name

    def collect_images(self, folder_path: str) -> list:
        exts = {".png", ".jpg", ".jpeg", ".webp"}
        img_paths = []
        for root, _, files in os.walk(folder_path):
            for fname in files:
                if fname.startswith("."):
                    continue
                if os.path.splitext(fname)[1].lower() in exts:
                    img_paths.append(os.path.join(root, fname))
        img_paths.sort(key=self._natural_sort_key)
        return img_paths

    def process_folder_to_excel(
        self,
        folder_path: str,
        excel_path: str = None,
        sheet_name: str = "交付数据",
        platform: str = "抖音",
        category: str = "房券",
    ) -> dict:
        norm_folder = os.path.normpath(folder_path)
        batch_name = os.path.basename(norm_folder)
        crawl_time = self._parse_batch_date(batch_name)

        if excel_path is None:
            excel_path = os.path.join(norm_folder, "jiudian.xlsx")

        img_paths = self.collect_images(norm_folder)
        if not img_paths:
            raise FileNotFoundError(f"未在目录中找到图片: {norm_folder}")

        if os.path.exists(excel_path):
            wb = openpyxl.load_workbook(excel_path)
            ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
        else:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = sheet_name
            ws.append(self.EXCEL_COLUMNS)

        headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        for col_name in self.EXCEL_COLUMNS:
            if col_name not in headers:
                new_col_idx = len(headers) + 1
                hdr_cell = ws.cell(1, new_col_idx, value=col_name)
                if new_col_idx > 1:
                    prev_hdr = ws.cell(1, new_col_idx - 1)
                    if prev_hdr.has_style:
                        hdr_cell.font = copy(prev_hdr.font)
                        hdr_cell.alignment = copy(prev_hdr.alignment)
                        hdr_cell.border = copy(prev_hdr.border)
                        hdr_cell.fill = copy(prev_hdr.fill)
                headers.append(col_name)

        # 若表格中已存在同批次数据，先清理再重写，避免重复运行产生重复行
        if "批次" in headers:
            batch_col_idx = headers.index("批次") + 1
            for r in range(ws.max_row, 1, -1):
                if str(ws.cell(r, batch_col_idx).value or "").strip() == batch_name:
                    ws.delete_rows(r, 1)

        template_row_idx = 2 if ws.max_row >= 2 else None

        success_count = 0
        failed_files = []

        for idx, img_path in enumerate(img_paths, start=1):
            rel_path = os.path.relpath(img_path, norm_folder)
            parent_dir = os.path.basename(os.path.dirname(img_path))
            fallback_hotel = parent_dir if os.path.dirname(img_path) != norm_folder else None
            print(f"\n[{idx}/{len(img_paths)}] 正在处理: {rel_path}")

            try:
                _, excel_row = self.process_image(img_path)
            except Exception as exc:
                print(f"处理失败 [{rel_path}]: {exc}")
                failed_files.append((rel_path, str(exc)))
                continue

            row_data = {
                "批次": batch_name,
                "抓取时间": crawl_time,
                "平台分类": platform,
                "产品分类": category,
                "图片路径": img_path,
                **excel_row,
            }
            if not row_data.get("酒店名称") and fallback_hotel:
                row_data["酒店名称"] = fallback_hotel

            target_row = ws.max_row + 1
            for col_idx, col_name in enumerate(headers, start=1):
                cell = ws.cell(target_row, col_idx, value=row_data.get(col_name))
                if template_row_idx is not None:
                    tpl_cell = ws.cell(template_row_idx, col_idx)
                    if tpl_cell.has_style:
                        cell.font = copy(tpl_cell.font)
                        cell.alignment = copy(tpl_cell.alignment)
                        cell.number_format = tpl_cell.number_format
                        cell.border = copy(tpl_cell.border)
                        cell.fill = copy(tpl_cell.fill)

            success_count += 1

        wb.save(excel_path)
        validation_issues = self.validate_excel(
            excel_path, sheet_name=sheet_name, batch_name=batch_name
        )
        summary = {
            "batch": batch_name,
            "total": len(img_paths),
            "success": success_count,
            "failed": failed_files,
            "excel_path": excel_path,
            "validation_issues": validation_issues,
        }
        print(
            f"\n全部完成！批次: {batch_name} | 成功: {success_count}/{len(img_paths)} | 写入表格: {excel_path}"
        )
        if failed_files:
            print(f"失败列表: {failed_files}")
        return summary

    def validate_excel(
        self,
        excel_path: str,
        sheet_name: str = "交付数据",
        batch_name: str = None,
    ) -> list:
        """校验表格数据，识别缺失、价格异常、字段错位等可疑记录并提示人工复核"""
        wb = openpyxl.load_workbook(excel_path, data_only=True)
        ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
        headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        col_idx = {name: i for i, name in enumerate(headers) if name}

        issues = []
        checked_rows = 0

        for r in range(2, ws.max_row + 1):
            row_vals = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
            if all(v is None or str(v).strip() == "" for v in row_vals):
                continue

            get = lambda k: row_vals[col_idx[k]] if k in col_idx else None
            row_batch = str(get("批次") or "").strip()
            if batch_name and row_batch != str(batch_name):
                continue

            checked_rows += 1
            reasons = []

            hotel = str(get("酒店名称") or "").strip()
            product = str(get("产品名称") or "").strip()
            room_name = str(get("房型名称") or "").strip()
            nights_str = str(get("间夜") or "").strip()
            notice = str(get("是否可分次预约") or "").strip()
            has_bf = str(get("是否含早") or "").strip()
            orig_price = get("划线价")
            disc_amt = get("优惠金额")
            disc_rate = get("优惠折扣")
            curr_price = get("优惠后金额")
            sales = str(get("销量") or "").strip()
            content = str(get("套餐内容") or "").strip()

            # 1. 必填项缺失
            for field_name, val in [
                ("酒店名称", hotel),
                ("产品名称", product),
                ("房型名称", room_name),
                ("间夜", nights_str),
                ("是否含早", has_bf),
                ("套餐内容", content),
            ]:
                if not val:
                    reasons.append(f"{field_name}为空")

            # 2. 价格与折扣校验
            if curr_price is None or not isinstance(curr_price, (int, float)):
                reasons.append("优惠后金额缺失或非数字")
            elif curr_price <= 0:
                reasons.append(f"优惠后金额异常({curr_price})")
            elif curr_price < 50:
                reasons.append(f"优惠后金额过低({curr_price})，疑似OCR粘连或截断")

            if orig_price is None or not isinstance(orig_price, (int, float)):
                reasons.append("划线价缺失")
            elif orig_price <= 0:
                reasons.append(f"划线价异常({orig_price})")

            if (
                isinstance(curr_price, (int, float))
                and isinstance(orig_price, (int, float))
                and orig_price > 0
            ):
                if curr_price > orig_price:
                    reasons.append(f"优惠后金额({curr_price})大于划线价({orig_price})")
                if isinstance(disc_amt, (int, float)) and abs(
                    (orig_price - disc_amt) - curr_price
                ) > 1.0:
                    reasons.append(
                        f"价格算术不一致(划线价{orig_price}-优惠{disc_amt}!=现价{curr_price})"
                    )

            if disc_rate is None or not isinstance(disc_rate, (int, float)):
                reasons.append("优惠折扣缺失")
            elif disc_rate <= 0 or disc_rate > 10:
                reasons.append(f"优惠折扣异常({disc_rate})")

            # 3. 房型、间夜、产品名、含早一致性校验
            if room_name and not re.search(
                r"房|间|套|屋|居|墅|院|阁|轩|Suite|Villa", room_name, re.I
            ):
                reasons.append(f"房型名称疑似误提取为床型/规格({room_name})")

            if nights_str:
                m_n = re.search(r"(\d+)", nights_str)
                if not m_n or int(m_n.group(1)) <= 0 or int(m_n.group(1)) > 10:
                    reasons.append(f"间夜数异常({nights_str})")

            if product and (len(product) < 8 or product.endswith(("|", "丨", "+"))):
                reasons.append(f"产品名称疑似不完整({product})")

            if has_bf == "是" and re.search(r"不含早|无早", f"{product} {content}"):
                reasons.append("是否含早为'是'，但文本含'不含早/无早'")
            elif has_bf == "否" and re.search(
                r"含早|双早|单早|早餐", f"{product} {content}"
            ):
                reasons.append("是否含早为'否'，但文本含早餐关键词")

            if not notice:
                reasons.append("是否可分次预约为空")
            if not sales:
                reasons.append("销量为空")

            if reasons:
                issues.append(
                    {
                        "row": r,
                        "batch": row_batch,
                        "hotel": hotel,
                        "product": product,
                        "image_path": str(get("图片路径") or "").strip(),
                        "reasons": reasons,
                    }
                )

        print(f"\n=== 表格数据校验报告（共检查 {checked_rows} 行） ===")
        if not issues:
            print("未发现异常字段，全部通过校验。")
        else:
            print(f"发现 {len(issues)} 行存在可疑/异常字段，建议人工复核：")
            for item in issues:
                prod_preview = (
                    item["product"][:28] + "..."
                    if len(item["product"]) > 28
                    else item["product"]
                )
                img_info = f" | 图片: {item['image_path']}" if item["image_path"] else ""
                print(
                    f"  - 第 {item['row']} 行 | {item['hotel']} | {prod_preview}{img_info}\n"
                    f"    异常项: {'；'.join(item['reasons'])}"
                )
        return issues


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="抖音酒店套餐长图批量解析并写入 Excel")
    parser.add_argument(
        "--folder",
        default="/Users/wwf/work/AIB/项目/直客通/20261207",
        help="待处理图片文件夹路径（文件夹名将作为批次和抓取时间）",
    )
    parser.add_argument(
        "--excel",
        default=None,
        help="输出 Excel 路径（默认写入 <folder>/jiudian.xlsx）",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="仅校验现有 Excel 表格中的异常字段，不重新识别图片",
    )
    args = parser.parse_args()

    extractor = DouyinHybridExtractor(
        ocr_url="http://192.168.7.238:8981/ocrfile",
        llm_url="http://192.168.7.204:11434/v1/chat/completions",
        model_name="qwen2.5:7b",
    )
    if args.validate_only:
        norm_folder = os.path.normpath(args.folder)
        batch_name = os.path.basename(norm_folder)
        excel_path = args.excel or os.path.join(norm_folder, "jiudian.xlsx")
        extractor.validate_excel(excel_path, batch_name=batch_name)
    else:
        extractor.process_folder_to_excel(args.folder, args.excel)
