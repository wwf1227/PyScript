from concurrent.futures import ThreadPoolExecutor
import json
import re
import cv2
import requests


from concurrent.futures import ThreadPoolExecutor
import json
import re
import cv2
import requests


class DouyinOCRClient:

    def __init__(
        self, ocr_url: str = "http://192.168.7.238:8981/ocrfile"
    ):
        self.ocr_url = ocr_url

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
            cy = (
                (center[1] + y_offset)
                if len(center) == 2
                else (y_min + y_max) / 2
            )

            parsed.append({
                "text": text,
                "conf": conf,
                "x_min": x_min,
                "x_max": x_max,
                "x_center": cx,
                "y_min": y_min,
                "y_max": y_max,
                "y_center": cy,
                "height": y_max - y_min,
            })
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

    def extract_fields(self, boxes: list, img_w: int) -> dict:
        """针对抖音酒旅长图的通用提取规则（兼容常规款 & 秒杀款 & 带图权益款）"""
        result = {
            "package_name": None,
            "hotel_name": None,
            "current_price": None,
            "original_price": None,
            "discount_amount": None,
            "discount_rate": None,
            "sales": None,
            "notice": None,
            "room_info": {
                "rule": None,
                "nights": None,
                "options": [],
            },
            "has_breakfast": False,
            "dining_info": {
                "summary": None,
                "items": [],
            },
            "enjoy_info": {
                "summary": None,
                "items": [],
            },
        }

        # 1. 定位关键区域锚点
        y_price_anchor = None
        y_detail_start = float("inf")
        y_room_start = None
        benefit_headers = []

        for b in boxes:
            txt = b["text"]
            # 去掉 ^ 限制，兼容“秒杀价 ¥1499”、“券后价 ¥1499”或纯“￥1699”
            if (
                y_price_anchor is None
                and re.search(r"[¥￥]\s*\d+", txt)
                and 350 < b["y_center"] < 1500
            ):
                y_price_anchor = b["y_min"]
            elif "套餐详情" in txt:
                y_detail_start = min(y_detail_start, b["y_min"])
            elif re.search(r"(房型\d+选\d+.*|可用房型.*)", txt):
                y_room_start = b["y_max"]
                m_rule = re.search(r"(房型\d+选\d+.*|可用房型.*)", txt)
                if m_rule:
                    clean_rule = m_rule.group(1).strip()
                    result["room_info"]["rule"] = clean_rule
                    m_nights = re.search(r"共(\d+)晚", clean_rule)
                    if m_nights:
                        result["room_info"]["nights"] = int(m_nights.group(1))
            elif re.search(r"包含\d+项权益", txt):
                benefit_headers.append(b)

        benefit_headers.sort(key=lambda b: b["y_center"])
        if y_price_anchor is None:
            y_price_anchor = 750

        # ================= 2. 价格、优惠金额、折扣与销量提取 =================
        price_zone = [
            b
            for b in boxes
            if y_price_anchor - 40 <= b["y_center"] <= y_price_anchor + 240
        ]
        y_price_bottom = y_price_anchor
        for b in price_zone:
            txt = b["text"]
            # 匹配首个 ¥ 后的数字（兼容 “秒杀价 ¥1499/2晚” 和 “￥16992晚”）
            m_curr = re.search(r"[¥￥]\s*(\d+(?:\.\d+)?)(?=\D|$)", txt)
            if m_curr and result["current_price"] is None:
                val_str = m_curr.group(1)
                if re.search(r"[¥￥]\s*\d+晚", txt) and len(val_str) >= 4:
                    val_str = val_str[:-1]
                result["current_price"] = float(val_str)
                y_price_bottom = max(y_price_bottom, b["y_max"])

            # 兼容“预计省4089元”、“共省300元”、“共减994元”、“直降500元”
            m_disc = re.search(
                r"(?:预计省|共减|共省|直降|立减|已减|优惠|省)\s*(\d+(?:\.\d+)?)\s*元?",
                txt,
            )
            if m_disc:
                result["discount_amount"] = float(m_disc.group(1))
                y_price_bottom = max(y_price_bottom, b["y_max"])

            m_sales = re.search(r"[已日]售\s*(\d+\+?)", txt)
            if m_sales and result["sales"] is None:
                result["sales"] = f"已售{m_sales.group(1)}"

        if result["current_price"] and result["discount_amount"]:
            result["original_price"] = round(
                result["current_price"] + result["discount_amount"], 2
            )
        if result["current_price"] and result["original_price"]:
            result["discount_rate"] = round(
                (result["current_price"] / result["original_price"]) * 10, 1
            )

        # ================= 3. 多行套餐名称精准组装 =================
        header_boxes = [
            b
            for b in boxes
            if y_price_bottom - 5 <= b["y_center"] < y_detail_start
        ]
        first_line = None
        for b in header_boxes:
            txt = b["text"]
            # 排除价格残余、秒杀状态、弹幕标签
            if re.search(
                r"[¥￥]|直降|共减|共省|预计省|限时抢购|限时秒杀|比日|团购低|周销量|人逛过|人气热销|人回购|评价提到|回头客|放心住|无房必赔|服务|须知",
                txt,
            ):
                continue
            if (b["x_max"] - b["x_min"]) > 150:
                first_line = b
                break

        if first_line:
            ref_x_min = first_line["x_min"]
            ref_height = first_line["height"]
            last_y_max = first_line["y_max"]
            title_lines = [first_line["text"]]

            for b in header_boxes[header_boxes.index(first_line) + 1 :]:
                txt = b["text"]
                # 遇到抖音下方 UI 栏立刻截断（新增：回头客、放心住、心动理由等）
                if re.search(
                    r"周销量|\d+\+?人逛过|回头客|评价提到|放心住|心动理由|无房必赔|不约可退|随时退|过期自动退|服务|须知|使用流程|适用门店",
                    txt,
                ):
                    break
                if (b["y_min"] - last_y_max) > ref_height * 0.75:
                    break
                if abs(b["x_min"] - ref_x_min) > 25:
                    break
                if not (ref_height * 0.7 <= b["height"] <= ref_height * 1.3):
                    break

                title_lines.append(txt)
                last_y_max = b["y_max"]

            full_title = "".join(title_lines).strip()
            full_title = re.sub(
                r"(通兑|可享|可用)1([\u4e00-\u9fa5])", r"\1丨\2", full_title
            )
            result["package_name"] = full_title

        # 秒杀商品销量兜底（从“回头客590”或“590人回购”提取）
        if result["sales"] is None:
            for b in boxes:
                m_rep = re.search(r"回头客\s*(\d+\+?)|(\d+\+?)\s*人回购", b["text"])
                if m_rep:
                    num = m_rep.group(1) or m_rep.group(2)
                    result["sales"] = f"回头客{num}"
                    break

        # ================= 4. 须知 & 酒店名称提取 =================
        for b in header_boxes:
            txt = b["text"]
            if txt.startswith("须知"):
                inline_content = re.sub(r"^须知[:：\s]*", "", txt).strip()
                if inline_content:
                    result["notice"] = inline_content
                else:
                    same_row_texts = [
                        other["text"].strip()
                        for other in header_boxes
                        if other is not b
                        and abs(other["y_center"] - b["y_center"]) < 25
                        and other["x_min"] >= b["x_max"] - 10
                    ]
                    if same_row_texts:
                        result["notice"] = " ".join(same_row_texts)

        for b in header_boxes:
            txt = b["text"]
            if (
                "适用门店" not in txt
                and re.search(
                    r"(?:酒店|民宿|度假村|客栈|山庄|温泉|公馆|宾馆|营地|庄园)$",
                    txt,
                )
                and len(txt) <= 28
            ):
                result["hotel_name"] = txt
                break

        if not result["hotel_name"]:
            for b in header_boxes:
                if re.search(
                    r"\d\.\d\s*(?:超棒|推荐|不错|很好|分)", b["text"]
                ):
                    above_candidates = [
                        other
                        for other in header_boxes
                        if 15 < (b["y_center"] - other["y_center"]) < 95
                        and "适用门店" not in other["text"]
                        and "通用>" not in other["text"]
                    ]
                    if above_candidates:
                        above_candidates.sort(key=lambda x: -x["y_center"])
                        result["hotel_name"] = above_candidates[0]["text"]
                    break

        # ================= 5. 【住】套餐房型列表 =================
        if y_room_start:
            y_room_end = (
                benefit_headers[0]["y_min"]
                if benefit_headers
                else y_room_start + 650
            )
            room_boxes = [
                b
                for b in boxes
                if y_room_start < b["y_center"] < y_room_end
            ]
            mid_x = img_w / 2.0
            left_col = [b for b in room_boxes if b["x_center"] < mid_x]
            right_col = [b for b in room_boxes if b["x_center"] >= mid_x]

            for col in (left_col, right_col):
                col.sort(key=lambda b: b["y_center"])
                texts = [
                    b["text"].rstrip(">》 ")
                    for b in col
                    if not b["text"].isdigit()
                ]
                if texts:
                    result["room_info"]["options"].append({
                        "name": texts[0],
                        "spec": " ".join(texts[1:]) if len(texts) > 1 else "",
                    })

        # ================= 6. 【餐】与【享】权益板块分离提取 =================
        if benefit_headers:
            groups = []
            # 首条权益与“包含X项权益”标题的最大距离放宽至 0.48 * img_w（兼容上方有配图卡片的样式）
            max_first_gap = img_w * 0.48
            # 条目与条目之间的最大间距保持紧凑（约 120px），防止吸进底部品牌海报
            max_item_gap = img_w * 0.13

            for i, hdr in enumerate(benefit_headers):
                start_y = hdr["y_center"]
                next_start_y = (
                    benefit_headers[i + 1]["y_min"]
                    if i + 1 < len(benefit_headers)
                    else float("inf")
                )

                m_sum = re.search(r"(包含\d+项权益)", hdr["text"])
                clean_summary = (
                    m_sum.group(1) if m_sum else hdr["text"].strip()
                )

                section_boxes = [
                    b
                    for b in boxes
                    if start_y + 20 < b["y_center"] < next_start_y
                    and b["x_min"] < img_w * 0.15
                    and b["x_center"] < img_w * 0.78
                ]
                section_boxes.sort(key=lambda b: b["y_center"])

                items = []
                last_y = start_y
                for idx_item, b in enumerate(section_boxes):
                    allowed_gap = max_first_gap if idx_item == 0 else max_item_gap
                    if (b["y_center"] - last_y) > allowed_gap:
                        break
                    txt = b["text"].strip()
                    if len(txt) >= 2 and b["height"] <= 85:
                        items.append(txt)
                        last_y = b["y_center"]

                groups.append({
                    "raw_header": hdr["text"],
                    "summary": clean_summary,
                    "items": items,
                })

            dining_keywords = (
                r"早餐|正餐|晚餐|午餐|下午茶|餐饮|自助餐|迷你吧|Mini\s*Bar|欢迎水果|宵夜|双早|单早"
            )
            for grp in groups:
                joined_items = " ".join(grp["items"])
                is_dining = grp["raw_header"].startswith("餐") or bool(
                    re.search(dining_keywords, joined_items, re.IGNORECASE)
                )

                if is_dining:
                    result["dining_info"]["summary"] = grp["summary"]
                    result["dining_info"]["items"].extend(grp["items"])
                else:
                    if result["enjoy_info"]["summary"] is None:
                        result["enjoy_info"]["summary"] = grp["summary"]
                    else:
                        result["enjoy_info"][
                            "summary"
                        ] += f" / {grp['summary']}"
                    result["enjoy_info"]["items"].extend(grp["items"])

                for it in grp["items"]:
                    if "早" in it and not re.search(r"不含早|无早", it):
                        result["has_breakfast"] = True

        if (
            not result["has_breakfast"]
            and result["package_name"]
            and re.search(
                r"双早|单早|含早|早餐", result["package_name"]
            )
        ):
            result["has_breakfast"] = True

        return result

    def format_for_excel_row(self, data: dict) -> dict:
        """将识别结果映射为 jiudian.xlsx [交付数据] 表的 12 个标准列（暂不写入文件）"""
        room_names = "\n".join(
            opt["name"] for opt in data["room_info"]["options"]
        )
        nights_str = (
            f"{data['room_info']['nights']}间夜"
            if data["room_info"]["nights"]
            else ""
        )

        content_lines = ["住："]
        if data["room_info"]["rule"]:
            content_lines.append(data["room_info"]["rule"])
        for opt in data["room_info"]["options"]:
            content_lines.append(opt["name"])

        if data["dining_info"]["items"]:
            summary = data["dining_info"]["summary"] or ""
            content_lines.append(f"餐：{summary}")
            content_lines.extend(data["dining_info"]["items"])

        if data["enjoy_info"]["items"]:
            summary = data["enjoy_info"]["summary"] or ""
            content_lines.append(f"享：{summary}")
            content_lines.extend(data["enjoy_info"]["items"])

        return {
            "酒店名称": data["hotel_name"],
            "产品名称": data["package_name"],
            "房型名称": room_names,
            "间夜": nights_str,
            "是否可分次预约": data["notice"],
            "是否含早": "是" if data["has_breakfast"] else "否",
            "划线价": data["original_price"],
            "优惠金额": data["discount_amount"],
            "优惠折扣": data["discount_rate"],
            "优惠后金额": data["current_price"],
            "销量": data["sales"],
            "套餐内容": "\n".join(content_lines),
        }

if __name__ == "__main__":
    client = DouyinOCRClient("http://192.168.7.238:8981/ocrfile")
    img_file = "/Users/wwf/work/AIB/项目/直客通/20261207/温州楠溪江鸿居温泉酒店/2.png"
    boxes, width = client.recognize_long_image(img_file)
    parsed_data = client.extract_fields(boxes, width)

    print("=== 结构化识别结果 ===")
    print(json.dumps(parsed_data, ensure_ascii=False, indent=2))

    print("\n=== 对应 Excel 表格列预览 ===")
    excel_row = client.format_for_excel_row(parsed_data)
    print(json.dumps(excel_row, ensure_ascii=False, indent=2))