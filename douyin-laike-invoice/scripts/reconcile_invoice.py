"""Check already observed bill and invoice facts before preparing an upload."""

import argparse
import json
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile, is_zipfile


MONEY = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{1,2})?")
PERIOD = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
FORMATS = {"pdf", "ofd", "zip"}


def cents(value, field):
    if not isinstance(value, str) or not MONEY.fullmatch(value.strip()):
        raise ValueError(f"{field} 必须是最多两位小数的十进制金额字符串")
    return int(Decimal(value.strip().replace(",", "")) * 100)


def normalize(value):
    return value.strip().upper() if isinstance(value, str) else ""


def format_set(values, field):
    if not isinstance(values, list) or not values:
        raise ValueError(f"{field} 需提供已核实的格式列表")
    result = {normalize(value).lower().lstrip(".") for value in values}
    if not result <= FORMATS:
        raise ValueError(f"{field} 含未知的电子发票格式")
    return result


def filename_matches(filename, number, verified_number, issues):
    tokens = re.findall(r"(?<![0-9])[0-9]{20}(?![0-9])", filename)
    if not number or (verified_number is not None and normalize(verified_number) != number):
        issues.append("附件票号与目标发票无法匹配")
    elif tokens and set(tokens) != {number}:
        issues.append("附件文件名票号与目标发票不一致")
    elif not tokens and verified_number is None:
        issues.append("文件名无数电票号，请从原票或交付记录核验票号")


def check_archive(file, number, verified_number, inner_formats, issues):
    with ZipFile(file) as package:
        entries = [item for item in package.infolist() if not item.is_dir()]
        if len(entries) != 1:
            issues.append("单票 ZIP 应只包含一张原票")
            return
        entry = entries[0]
        name = PurePosixPath(entry.filename)
        if "\\" in entry.filename or len(name.parts) != 1 or name.suffix.lower().lstrip(".") not in inner_formats:
            issues.append("单票 ZIP 应直接包含当前票种接受的原件，不能含子目录")
            return
        filename_matches(name.name, number, verified_number, issues)
        with package.open(entry) as stream:
            if name.suffix.lower() == ".ofd":
                try:
                    with ZipFile(stream) as invoice:
                        valid = "OFD.xml" in invoice.namelist()
                except BadZipFile:
                    valid = False
            else:
                valid = stream.read(5) == b"%PDF-"
            if not valid:
                issues.append("ZIP 内文件内容与原件格式不符")


def check_attachment(upload, number, invoice_type, issues):
    platform = format_set(upload.get("platform_formats"), "platform_formats")
    preferred = upload.get("preferred_formats")
    allowed = platform if preferred is None else platform & format_set(preferred, "preferred_formats")
    file = Path(upload["file"])
    extension = file.suffix.lower().lstrip(".")
    if not allowed:
        issues.append("用户指定格式与当前票种允许格式无交集，请用户确认")
    elif extension not in allowed:
        issues.append("附件格式不符合平台和用户的要求")
    if not file.is_file():
        issues.append("原始发票附件未落盘")
        return
    verified_number = upload.get("file_invoice_number")
    if extension == "zip" and is_zipfile(file):
        default_formats = ["ofd"] if invoice_type == "special" else ["ofd", "pdf"]
        inner = format_set(upload.get("zip_entry_formats", default_formats), "zip_entry_formats")
        if not inner <= {"ofd", "pdf"}:
            raise ValueError("zip_entry_formats 只允许 OFD 或 PDF")
        check_archive(file, number, verified_number, inner, issues)
        return
    filename_matches(file.name, number, verified_number, issues)
    if extension == "pdf":
        with file.open("rb") as stream:
            valid = stream.read(5) == b"%PDF-"
    elif extension == "ofd":
        valid = is_zipfile(file)
        if valid:
            with ZipFile(file) as package:
                valid = "OFD.xml" in package.namelist()
    else:
        valid = False
    if not valid:
        issues.append("附件内容与声明的文件格式不符")


def reconcile(data):
    bill = data["bill"]
    invoice = data["invoice"]
    issues = []
    for field, label in (
        ("period", "账期"),
        ("buyer_name", "购方抬头"),
        ("buyer_tax_id", "购方税号"),
        ("seller_name", "销方抬头"),
        ("seller_tax_id", "销方税号"),
    ):
        source = normalize(bill.get(field))
        if not source or source != normalize(invoice.get(field)):
            issues.append(f"{label}缺失或不一致")
    if not PERIOD.fullmatch(normalize(bill.get("period"))):
        issues.append("账期必须使用 YYYY-MM")

    total = cents(invoice["total"], "invoice.total")
    if total != cents(bill["total"], "bill.total"):
        issues.append("发票价税合计与账单不符")
    if total <= 0:
        issues.append("零额或负额需按当期账单规则人工核实")
    if cents(invoice["net"], "invoice.net") + cents(invoice["tax"], "invoice.tax") != total:
        issues.append("不含税金额加税额与价税合计不符")
    if invoice.get("type") not in {"ordinary", "special"}:
        issues.append("票种缺失或不受支持")
    if "confirmed_type" in data and invoice.get("type") != data["confirmed_type"]:
        issues.append("票种与商家已确认的口径不符")

    if "lines" in invoice:
        lines = invoice["lines"]
        if not isinstance(lines, list) or not lines:
            raise ValueError("invoice.lines 必须是非空明细数组")
        line_total = 0
        for index, line in enumerate(lines, 1):
            gross = cents(line["gross"], f"第 {index} 行含税金额")
            line_total += gross
            if "net" in line or "tax" in line:
                if cents(line["net"], f"第 {index} 行不含税金额") + cents(line["tax"], f"第 {index} 行税额") != gross:
                    issues.append(f"第 {index} 行不含税金额加税额与含税金额不符")
        if line_total != total:
            issues.append("发票明细加总与价税合计不符")

    if "upload" in data:
        status = bill.get("status")
        reupload = status == "returned" and data["upload"].get("reupload_authorized") is True
        if status != "pending" and not reupload:
            issues.append("账单状态不是待交，请先核查交票记录或退回原因")
        check_attachment(data["upload"], normalize(invoice.get("number")), invoice.get("type"), issues)
    return {"ok": not issues, "issues": issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="JSON path or - for standard input")
    file = parser.parse_args().input
    try:
        data = json.load(sys.stdin) if file == "-" else json.loads(Path(file).read_text(encoding="utf-8-sig"))
        result = reconcile(data)
    except (ValueError, InvalidOperation, KeyError, TypeError, AttributeError, OSError, BadZipFile, RuntimeError) as error:
        result = {"ok": False, "issues": [f"无法完成核验：{error}"]}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
