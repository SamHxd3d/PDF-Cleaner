# -*- coding: utf-8 -*-
"""PDF 清理工具 v1.3

依赖：
    python -m pip install -U pikepdf tkinterdnd2

说明：
- 支持批量处理 PDF、拖拽导入、输出目录选择。
- 可按选项处理打开密码、权限限制和数字签名字段。
- 原文件不会被覆盖，处理结果另存为 *_cleaned.pdf。
- 修改后的副本不再具有原数字签名的有效性，不应用于官方提交或归档。
"""

from __future__ import annotations

import os
import sys
import time
import secrets
import traceback
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog
from tkinter.scrolledtext import ScrolledText

import pikepdf
from pikepdf import Pdf, Name

try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    DND_AVAILABLE = True
except ImportError:
    TkinterDnD = None
    DND_FILES = None
    DND_AVAILABLE = False


APP_VERSION = "1.3"


# ============================================================
# PDF 核心处理
# ============================================================
def open_pdf(input_path: str, password: str = "") -> Pdf:
    return Pdf.open(input_path, password=password)


def _get_inherited_field_type(obj):
    """读取 Widget 自身或其父字段继承的 /FT。"""
    current = obj
    visited = set()

    while current is not None:
        try:
            objgen = tuple(current.objgen)
            if objgen != (0, 0):
                if objgen in visited:
                    break
                visited.add(objgen)

            field_type = current.get("/FT")
            if field_type is not None:
                return field_type
            current = current.get("/Parent")
        except Exception:
            break

    return None


def _get_object_key(obj):
    """为 PDF 间接对象生成稳定标识；直接对象返回 None。"""
    try:
        objgen = tuple(obj.objgen)
        if objgen != (0, 0):
            return objgen
    except Exception:
        pass
    return None


def _same_pdf_object(left, right) -> bool:
    left_key = _get_object_key(left)
    right_key = _get_object_key(right)
    if left_key is not None and right_key is not None:
        return left_key == right_key
    try:
        return left == right
    except Exception:
        return left is right


def collect_signature_widgets(pdf):
    """在签名字段被禁用前，收集页面上的签名 Widget。"""
    result = []
    for page in pdf.pages:
        try:
            annots = page.get("/Annots", [])
            targets = []
            for annot in annots:
                try:
                    if (
                        annot.get("/Subtype") == Name.Widget
                        and _get_inherited_field_type(annot) == Name.Sig
                    ):
                        targets.append(annot)
                except Exception:
                    continue
            if targets:
                result.append((page, targets))
        except Exception:
            continue
    return result


def count_signature_widgets(pdf) -> int:
    return sum(len(targets) for _, targets in collect_signature_widgets(pdf))


def count_form_fields(pdf) -> int:
    try:
        if "/AcroForm" not in pdf.Root:
            return 0
        return len(pdf.acroform.fields)
    except Exception:
        return -1


def remove_sig_data_keep_appearance(pdf):
    """禁用数字签名字段，保留页面上原有的签名外观批注。"""
    if "/AcroForm" not in pdf.Root:
        return {"fields_before": 0, "fields_after": 0, "widgets": 0}

    fields_before = count_form_fields(pdf)
    widgets = count_signature_widgets(pdf)
    pdf.acroform.disable_digital_signatures()
    fields_after = count_form_fields(pdf)

    return {
        "fields_before": fields_before,
        "fields_after": fields_after,
        "widgets": widgets,
    }


def remove_all_signatures_and_widgets(pdf):
    """禁用签名字段，并删除签名 Widget；普通表单控件不处理。"""
    signature_pages = collect_signature_widgets(pdf)
    widgets_found = sum(len(targets) for _, targets in signature_pages)
    fields_before = count_form_fields(pdf)

    if "/AcroForm" in pdf.Root:
        pdf.acroform.disable_digital_signatures()

    removed = 0
    for page, targets in signature_pages:
        try:
            current_annots = list(page.get("/Annots", []))
            kept = []
            for annot in current_annots:
                matched = any(_same_pdf_object(annot, target) for target in targets)
                if matched:
                    removed += 1
                else:
                    kept.append(annot)

            if kept:
                page["/Annots"] = pikepdf.Array(kept)
            elif "/Annots" in page:
                del page["/Annots"]
        except Exception:
            # 单页批注结构异常时继续处理其他页面；后续日志会反映数量差异。
            continue

    return {
        "fields_before": fields_before,
        "fields_after": count_form_fields(pdf),
        "widgets_found": widgets_found,
        "widgets_removed": removed,
    }


def inspect_pdf(pdf) -> dict:
    """读取可用于日志和输出复核的基本信息。"""
    encrypted = "/Encrypt" in pdf.trailer
    has_acroform = "/AcroForm" in pdf.Root
    has_xfa = False
    if has_acroform:
        try:
            has_xfa = "/XFA" in pdf.Root["/AcroForm"]
        except Exception:
            pass

    info = {
        "pages": len(pdf.pages),
        "pdf_version": getattr(pdf, "pdf_version", "未知"),
        "encrypted": encrypted,
        "user_password_matched": getattr(pdf, "user_password_matched", None),
        "owner_password_matched": getattr(pdf, "owner_password_matched", None),
        "has_acroform": has_acroform,
        "form_fields": count_form_fields(pdf),
        "signature_widgets": count_signature_widgets(pdf),
        "has_xfa": has_xfa,
    }
    return info


def build_encryption_option(pdf, password: str, settings: dict):
    """按两个独立选项构造保存加密参数。

    Pdf.save() 的 encryption 参数若省略，pikepdf 会移除原加密；
    因此这里显式指定 True / False / Encryption，避免误删密码或权限设置。
    """
    encrypted = "/Encrypt" in pdf.trailer
    remove_password = bool(settings["remove_password"])
    remove_perms = bool(settings["remove_perms"])

    if not encrypted:
        return False, "源文件未加密，输出保持未加密"

    if not remove_password and not remove_perms:
        return True, "保留原打开密码和权限设置"

    if remove_password and remove_perms:
        return False, "移除打开密码及全部权限限制"

    if remove_password:
        # 空 user password：打开文件不再要求密码。
        # 如果本次输入的是 owner password，则保留它；否则无法恢复原 owner password，
        # 因此生成新的随机 owner password。原用户权限位保持不变。
        if not password:
            # 空密码已能打开源文件，说明它本来就没有打开密码；保留原加密和权限。
            return True, "源文件可用空密码打开，保留原权限设置"
        owner_password = (
            password if getattr(pdf, "owner_password_matched", False)
            else secrets.token_urlsafe(32)
        )
        encryption = pikepdf.Encryption(
            user="",
            owner=owner_password,
            allow=pdf.allow,
        )
        if owner_password == password:
            return encryption, "移除打开密码；保留原权限位及已验证的所有者密码"
        return encryption, "移除打开密码并保留原权限位；所有者密码已安全重置（不显示）"

    # 仅去权限锁：保留本次输入的密码作为 user password，设置独立随机 owner password，
    # 并显式授予全部权限。这样不会因 user/owner 密码相同而触发阅读器兼容性问题。
    if not password:
        return False, "源文件可用空密码打开；移除权限限制并取消加密"

    encryption = pikepdf.Encryption(
        user=password,
        owner=secrets.token_urlsafe(32),
        allow=pikepdf.Permissions(
            accessibility=True,
            extract=True,
            modify_annotation=True,
            modify_assembly=True,
            modify_form=True,
            modify_other=True,
            print_highres=True,
            print_lowres=True,
        ),
    )
    return encryption, "保留本次输入的打开密码，移除权限限制（所有者密码已随机重置）"


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def get_program_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def get_default_output_folder() -> str:
    out = os.path.join(get_program_dir(), "PDF Cleaned")
    os.makedirs(out, exist_ok=True)
    return out


def make_output_path(input_path: str, output_dir: str) -> str:
    stem = os.path.splitext(os.path.basename(input_path))[0]
    candidate = os.path.join(output_dir, stem + "_cleaned.pdf")
    if not os.path.exists(candidate):
        return candidate

    index = 2
    while True:
        candidate = os.path.join(output_dir, f"{stem}_cleaned_{index}.pdf")
        if not os.path.exists(candidate):
            return candidate
        index += 1


def process_pdf(input_path, password, output_dir, settings, log_callback=None):
    """处理单个 PDF，并在保存后重新打开检查输出。"""
    def log(message):
        if log_callback:
            log_callback(message)

    started = time.perf_counter()
    input_size = os.path.getsize(input_path)
    log(f"输入文件大小：{format_size(input_size)}")

    pdf = open_pdf(input_path, password)
    try:
        before = inspect_pdf(pdf)
        log(
            "PDF 信息："
            f"{before['pages']} 页 | PDF {before['pdf_version']} | "
            f"加密={'是' if before['encrypted'] else '否'} | "
            f"AcroForm字段={before['form_fields']} | "
            f"签名Widget={before['signature_widgets']}"
        )

        if before["encrypted"]:
            log(
                "密码验证："
                f"用户密码匹配={before['user_password_matched']}，"
                f"所有者密码匹配={before['owner_password_matched']}"
            )
        if before["has_xfa"]:
            log("⚠️ 检测到 XFA 表单：pikepdf 不解析 XFA 数据，处理后请用原始文件核对表单功能。")
        if not before["has_acroform"]:
            log("表单结构：未发现 AcroForm。")

        sig_action = settings["sig_action"]
        sig_log = "未处理数字签名"

        if sig_action == 1:
            result = remove_sig_data_keep_appearance(pdf)
            removed_fields = (
                result["fields_before"] - result["fields_after"]
                if result["fields_before"] >= 0 and result["fields_after"] >= 0
                else 0
            )
            if removed_fields or result["widgets"]:
                sig_log = (
                    "已禁用数字签名字段，保留签名外观批注；"
                    "输出副本的原签名不再有效"
                )
            else:
                sig_log = "未发现可处理的数字签名字段"
            log(
                "签名处理：模式1（保留外观） | "
                f"字段数 {result['fields_before']} → {result['fields_after']} | "
                f"签名Widget外观数 {result['widgets']}"
            )
        elif sig_action == 2:
            result = remove_all_signatures_and_widgets(pdf)
            removed_fields = (
                result["fields_before"] - result["fields_after"]
                if result["fields_before"] >= 0 and result["fields_after"] >= 0
                else 0
            )
            if removed_fields or result["widgets_found"]:
                sig_log = (
                    "已禁用数字签名字段并删除签名Widget外观；"
                    "普通表单控件未主动删除，输出副本的原签名不再有效"
                )
            else:
                sig_log = "未发现可处理的数字签名字段或签名Widget"
            log(
                "签名处理：模式2（删除外观） | "
                f"字段数 {result['fields_before']} → {result['fields_after']} | "
                f"发现Widget {result['widgets_found']}，实际删除 {result['widgets_removed']}"
            )
            if result["widgets_removed"] != result["widgets_found"]:
                log("⚠️ 签名Widget删除数量与发现数量不一致，请检查输出文件。")
        else:
            log("签名处理：按设置保持不变。")

        encryption_option, encryption_desc = build_encryption_option(
            pdf, password, settings
        )
        log(f"加密处理：{encryption_desc}")

        output_dir = os.path.abspath(output_dir)
        os.makedirs(output_dir, exist_ok=True)
        if not os.path.isdir(output_dir):
            raise NotADirectoryError(f"输出路径不是文件夹：{output_dir}")

        output_path = make_output_path(input_path, output_dir)
        log(f"保存路径：{output_path}")
        log("正在写入 PDF（关闭线性化）...")

        pdf.save(
            output_path,
            linearize=False,
            encryption=encryption_option,
        )

    finally:
        pdf.close()

    if not os.path.isfile(output_path):
        raise FileNotFoundError(f"保存后未找到输出文件：{output_path}")

    output_size = os.path.getsize(output_path)
    if output_size <= 0:
        raise RuntimeError("输出文件大小为 0，文件可能未正确写入。")

    # 按设置推断输出打开密码，并重新打开验证文件。
    verify_password = "" if settings["remove_password"] else password
    if not settings["remove_password"] and settings["remove_perms"] and not password:
        verify_password = ""

    log("正在重新打开输出文件进行复核...")
    with open_pdf(output_path, verify_password) as check_pdf:
        after = inspect_pdf(check_pdf)
        log(
            "输出复核："
            f"{after['pages']} 页 | 加密={'是' if after['encrypted'] else '否'} | "
            f"AcroForm字段={after['form_fields']} | "
            f"签名Widget={after['signature_widgets']}"
        )

        if after["pages"] != before["pages"]:
            raise RuntimeError(
                f"输出页数异常：输入 {before['pages']} 页，输出 {after['pages']} 页。"
            )

        if hasattr(check_pdf, "check_pdf_syntax"):
            try:
                issues = check_pdf.check_pdf_syntax()
                if issues:
                    log(f"结构检查发现 {len(issues)} 条提示：")
                    for issue in issues[:20]:
                        log(f"  {issue}")
                    if len(issues) > 20:
                        log(f"  ... 其余 {len(issues) - 20} 条已省略")
                else:
                    log("结构检查：未发现语法或结构问题。")
            except Exception as exc:
                log(f"⚠️ 结构检查未能完成：{type(exc).__name__}: {exc}")

    elapsed = time.perf_counter() - started
    log(f"输出大小：{format_size(output_size)} | 单文件耗时：{elapsed:.2f} 秒")
    return output_path, sig_log, {
        "input_size": input_size,
        "output_size": output_size,
        "elapsed": elapsed,
        "before": before,
        "after": after,
    }


# ============================================================
# 设置窗口
# ============================================================
class SettingsDialog(tk.Toplevel):
    def __init__(self, parent, current_settings):
        super().__init__(parent)
        self.title("设置")
        self.geometry("500x580")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result = None
        s = current_settings

        frm1 = tk.LabelFrame(self, text="输出文件夹", padx=10, pady=8)
        frm1.pack(fill=tk.X, padx=10, pady=8)

        self.out_mode = tk.IntVar(value=s["output_mode"])
        tk.Radiobutton(
            frm1, text="原文件所在文件夹", variable=self.out_mode, value=0,
            command=self._on_out_mode
        ).pack(anchor="w")
        tk.Radiobutton(
            frm1, text="程序同目录 PDF Cleaned 文件夹", variable=self.out_mode,
            value=1, command=self._on_out_mode
        ).pack(anchor="w")

        row = tk.Frame(frm1)
        row.pack(fill=tk.X, pady=2)
        tk.Radiobutton(
            row, text="自定义：", variable=self.out_mode, value=2,
            command=self._on_out_mode
        ).pack(side=tk.LEFT)
        self.custom_path_var = tk.StringVar(value=s["custom_output_dir"])
        self.path_entry = tk.Entry(row, textvariable=self.custom_path_var, width=32)
        self.path_entry.pack(side=tk.LEFT, padx=2)
        self.browse_btn = tk.Button(row, text="浏览…", command=self._browse)
        self.browse_btn.pack(side=tk.LEFT)
        self._on_out_mode()

        frm2 = tk.LabelFrame(self, text="清理内容", padx=10, pady=8)
        frm2.pack(fill=tk.X, padx=10, pady=8)

        self.var_all = tk.BooleanVar()
        self.var_password = tk.BooleanVar(value=s["remove_password"])
        self.var_perms = tk.BooleanVar(value=s["remove_perms"])
        self.var_sig_keep = tk.BooleanVar(value=(s["sig_action"] == 1))
        self.var_sig_full = tk.BooleanVar(value=(s["sig_action"] == 2))

        tk.Checkbutton(
            frm2, text="全部", variable=self.var_all, command=self._toggle_all
        ).pack(anchor="w")
        tk.Checkbutton(
            frm2, text="去除打开密码", variable=self.var_password,
            command=self._on_item_change
        ).pack(anchor="w", padx=15)
        tk.Checkbutton(
            frm2, text="去除权限锁（禁止复制/打印/编辑等）",
            variable=self.var_perms, command=self._on_item_change
        ).pack(anchor="w", padx=15)

        sig_frame = tk.LabelFrame(
            frm2, text="数字签名处理（二选一）", padx=8, pady=6, fg="#d62828"
        )
        sig_frame.pack(fill=tk.X, padx=15, pady=(6, 4))
        tk.Label(
            sig_frame,
            text="⚠️ 修改会使原数字签名失效；输出仅供草稿检查，正式提交请使用原文件。",
            fg="#d62828", wraplength=380, justify=tk.LEFT
        ).pack(anchor="w", pady=(0, 4))
        tk.Checkbutton(
            sig_frame,
            text="禁用签名字段，保留印章外观（推荐）",
            variable=self.var_sig_keep, command=self._on_sig_keep_toggle
        ).pack(anchor="w")
        tk.Checkbutton(
            sig_frame,
            text="完全去除签名字段及印章外观（慎用）",
            variable=self.var_sig_full, command=self._on_sig_full_toggle
        ).pack(anchor="w", pady=(2, 0))

        self._refresh_all_state()

        btn_row = tk.Frame(self)
        btn_row.pack(fill=tk.X, padx=10, pady=10)
        tk.Button(btn_row, text="取消", width=10, command=self.destroy).pack(
            side=tk.RIGHT, padx=4
        )
        tk.Button(
            btn_row, text="保存", width=10, bg="#2478d4", fg="white",
            command=self._save
        ).pack(side=tk.RIGHT, padx=4)

        self.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width() - 500) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - 580) // 2
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def _on_out_mode(self):
        state = tk.NORMAL if self.out_mode.get() == 2 else tk.DISABLED
        self.path_entry.config(state=state)
        self.browse_btn.config(state=state)

    def _browse(self):
        directory = filedialog.askdirectory(parent=self, title="选择输出文件夹")
        if directory:
            self.custom_path_var.set(directory)

    def _toggle_all(self):
        enabled = self.var_all.get()
        self.var_password.set(enabled)
        self.var_perms.set(enabled)
        self.var_sig_keep.set(enabled)
        self.var_sig_full.set(False)
        self._refresh_all_state()

    def _on_item_change(self):
        self._refresh_all_state()

    def _on_sig_keep_toggle(self):
        if self.var_sig_keep.get():
            self.var_sig_full.set(False)
        self._refresh_all_state()

    def _on_sig_full_toggle(self):
        if self.var_sig_full.get():
            self.var_sig_keep.set(False)
        self._refresh_all_state()

    def _refresh_all_state(self):
        self.var_all.set(
            self.var_password.get()
            and self.var_perms.get()
            and (self.var_sig_keep.get() or self.var_sig_full.get())
        )

    def _save(self):
        mode = self.out_mode.get()
        custom_dir = self.custom_path_var.get().strip()

        if mode == 2:
            if not custom_dir:
                messagebox.showwarning("提示", "请选择自定义输出文件夹。", parent=self)
                return
            try:
                os.makedirs(custom_dir, exist_ok=True)
                if not os.path.isdir(custom_dir):
                    raise NotADirectoryError(custom_dir)
            except OSError as exc:
                messagebox.showerror(
                    "输出目录错误", f"无法创建输出目录：\n{exc}", parent=self
                )
                return

        if self.var_sig_keep.get():
            sig_action = 1
        elif self.var_sig_full.get():
            sig_action = 2
        else:
            sig_action = 0

        self.result = {
            "output_mode": mode,
            "custom_output_dir": custom_dir,
            "remove_password": self.var_password.get(),
            "remove_perms": self.var_perms.get(),
            "sig_action": sig_action,
        }
        self.destroy()


# ============================================================
# 主界面
# ============================================================
def show_startup_notice(root) -> bool:
    notice = (
        "用于处理您有权修改的 PDF。需要密码的文件必须提供正确密码。\n\n"
        "处理数字签名后，原签名将失效；输出仅供草稿检查。\n"
        "官方提交或正式归档请使用原始 PDF。\n\n"
        "原文件不会被覆盖。是否继续？"
    )
    return messagebox.askokcancel("PDF 清理工具 · 使用须知", notice, parent=root)


class PdfCleanerApp:
    def __init__(self, root):
        self.root = root
        try:
            self.root.iconbitmap("")
        except Exception:
            pass

        self.root.title(f"PDF 清理工具 · v{APP_VERSION}   Sam制作")
        self.root.geometry("760x620")
        self.root.minsize(600, 480)

        self.files = []
        self._file_keys = set()
        self.index = 0
        self.ok_count = 0
        self.fail_count = 0
        self.skip_count = 0
        self.busy = False
        self.batch_files = []
        self.batch_started_at = 0.0

        self.settings = {
            "output_mode": 0,
            "custom_output_dir": "",
            "remove_password": True,
            "remove_perms": True,
            "sig_action": 1,
        }

        toolbar = tk.Frame(root)
        toolbar.pack(fill=tk.X, padx=8, pady=6)
        self.add_button = tk.Button(
            toolbar, text="添加 PDF…", width=10, command=self.add_files
        )
        self.add_button.pack(side=tk.LEFT, padx=2)
        self.clear_button = tk.Button(
            toolbar, text="清空列表", width=8, command=self.clear_list
        )
        self.clear_button.pack(side=tk.LEFT, padx=2)
        self.settings_button = tk.Button(
            toolbar, text="设置…", width=8, command=self.open_settings
        )
        self.settings_button.pack(side=tk.LEFT, padx=10)
        self.default_button = tk.Button(
            toolbar, text="恢复默认", width=8, command=self.restore_default
        )
        self.default_button.pack(side=tk.LEFT, padx=2)
        self.start_button = tk.Button(
            toolbar, text="开始处理", width=10, bg="#2478d4", fg="white",
            command=self.start_process
        )
        self.start_button.pack(side=tk.RIGHT, padx=2)

        hint_frame = tk.LabelFrame(root, text="当前设置", padx=8, pady=6)
        hint_frame.pack(fill=tk.X, padx=8, pady=(2, 4))
        self.settings_hint = tk.Label(
            hint_frame, text="", fg="#d62828", anchor="w",
            font=("", 12, "bold"), justify=tk.LEFT
        )
        self.settings_hint.pack(fill=tk.X)
        self._flash_steps = 0
        self._update_settings_hint()
        self.root.after(300, self._flash_settings_hint)

        self.drop_frame = tk.LabelFrame(root, text="PDF 文件列表", padx=6, pady=6)
        self.drop_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        self.hint = tk.Label(
            self.drop_frame,
            text="将 PDF 文件拖到此区域，或点击“添加 PDF…”（支持多选）",
            fg="#666666", justify=tk.CENTER, pady=4
        )
        self.hint.pack(fill=tk.X)

        list_frame = tk.Frame(self.drop_frame)
        list_frame.pack(fill=tk.BOTH, expand=True)
        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.listbox = tk.Listbox(
            list_frame, selectmode=tk.EXTENDED, yscrollcommand=scrollbar.set,
            height=8
        )
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.config(command=self.listbox.yview)

        tk.Label(root, text="处理日志").pack(anchor="w", padx=8, pady=(3, 0))
        self.log_box = ScrolledText(root, height=8, wrap=tk.WORD)
        self.log_box.pack(fill=tk.BOTH, padx=8, pady=4)

        self.status = tk.StringVar(value="就绪")
        tk.Label(
            root, textvariable=self.status, anchor="w", relief=tk.SUNKEN
        ).pack(fill=tk.X, side=tk.BOTTOM)

        if DND_AVAILABLE:
            self.enable_drag_drop()
        self.log(
            f"就绪 | pikepdf {pikepdf.__version__} | "
            f"拖拽导入={'可用' if DND_AVAILABLE else '不可用'}"
        )
        if not DND_AVAILABLE:
            self.log("提示：安装 tkinterdnd2 可启用文件拖拽。")

    def log(self, text):
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.log_box.insert(tk.END, f"[{timestamp}] {text}\n")
        self.log_box.see(tk.END)
        self.root.update_idletasks()

    def set_busy(self, busy):
        self.busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for button in (
            self.add_button, self.clear_button, self.start_button,
            self.settings_button, self.default_button
        ):
            button.config(state=state)

    def _update_settings_hint(self):
        s = self.settings
        out_map = {
            0: "原文件所在文件夹",
            1: "程序同目录 PDF Cleaned",
            2: "自定义",
        }
        sig_map = {
            0: "不处理签名",
            1: "禁用签名字段·保留外观",
            2: "删除签名字段及外观",
        }
        line1 = f"输出位置：{out_map[s['output_mode']]}"
        if s["output_mode"] == 2:
            line1 += f"（{s['custom_output_dir']}）"

        options = []
        if s["remove_password"]:
            options.append("去打开密码")
        if s["remove_perms"]:
            options.append("去权限锁")
        options.append(sig_map[s["sig_action"]])
        self.settings_hint.config(text=line1 + "\n清理内容：" + "、".join(options))

    def _flash_settings_hint(self, times=6):
        self._flash_steps = times
        self._flash_tick()

    def _flash_tick(self):
        if self._flash_steps <= 0:
            self.settings_hint.config(bg=self.root.cget("bg"))
            return
        self._flash_steps -= 1
        bg = "#fffe00" if self._flash_steps % 2 == 0 else self.root.cget("bg")
        self.settings_hint.config(bg=bg)
        self.root.after(220, self._flash_tick)

    def open_settings(self):
        if self.busy:
            return
        dialog = SettingsDialog(self.root, self.settings)
        self.root.wait_window(dialog)
        if dialog.result:
            self.settings = dialog.result
            self._update_settings_hint()
            self._flash_settings_hint()
            self.log("设置已更新。")

    def restore_default(self):
        if self.busy:
            return
        if not messagebox.askyesno("恢复默认", "确定要恢复默认设置吗？"):
            return
        self.settings = {
            "output_mode": 0,
            "custom_output_dir": "",
            "remove_password": True,
            "remove_perms": True,
            "sig_action": 1,
        }
        self._update_settings_hint()
        self._flash_settings_hint()
        self.log("已恢复默认设置。")

    def enable_drag_drop(self):
        targets = [self.root, self.drop_frame, self.hint, self.listbox]
        registered = 0
        for widget in targets:
            try:
                widget.drop_target_register(DND_FILES)
                widget.dnd_bind("<<Drop>>", self.on_drop)
                registered += 1
            except Exception as exc:
                self.log(f"拖拽区域注册失败（{widget.winfo_class()}）：{exc}")
        if registered == 0:
            self.log("⚠️ 文件拖拽初始化失败，可使用“添加 PDF…”导入。")

    def on_drop(self, event):
        try:
            paths = self.root.tk.splitlist(event.data)
            count = sum(1 for path in paths if self._add_one(path))
            self.status.set(f"文件列表：{len(self.files)} 个")
            self.log(f"拖拽导入：新增 {count} 个 PDF，当前共 {len(self.files)} 个。")
        except Exception as exc:
            self.log(f"❌ 拖拽解析失败：{type(exc).__name__}: {exc}")
        return event.action

    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择 PDF 文件",
            filetypes=[("PDF 文件", "*.pdf *.PDF")],
        )
        if not paths:
            return
        count = sum(1 for path in paths if self._add_one(path))
        self.status.set(f"文件列表：{len(self.files)} 个")
        self.log(f"文件选择：新增 {count} 个 PDF，当前共 {len(self.files)} 个。")

    def _add_one(self, path):
        path = os.path.abspath(os.path.normpath(path))
        if not path.lower().endswith(".pdf") or not os.path.isfile(path):
            return False
        key = os.path.normcase(path)
        if key in self._file_keys:
            return False
        self._file_keys.add(key)
        self.files.append(path)
        self.listbox.insert(tk.END, path)
        return True

    def clear_list(self):
        if self.busy:
            return
        self.files.clear()
        self._file_keys.clear()
        self.listbox.delete(0, tk.END)
        self.log_box.delete("1.0", tk.END)
        self.status.set("就绪")

    def _resolve_output_dir(self, input_path):
        mode = self.settings["output_mode"]
        if mode == 0:
            return os.path.dirname(input_path)
        if mode == 1:
            return get_default_output_folder()
        return self.settings["custom_output_dir"]

    def start_process(self):
        if self.busy:
            return
        if not self.files:
            messagebox.showinfo("提示", "请先添加 PDF 文件。")
            return

        self.set_busy(True)
        self.index = 0
        self.ok_count = 0
        self.fail_count = 0
        self.skip_count = 0
        self.batch_files = list(self.files)
        self.batch_started_at = time.perf_counter()

        s = self.settings
        out_map = {
            0: "原文件夹",
            1: "程序同目录 PDF Cleaned",
            2: s["custom_output_dir"],
        }
        sig_map = {
            0: "不处理签名",
            1: "禁用签名字段并保留外观",
            2: "删除签名字段及外观",
        }
        self.log("========== 开始批量处理 ==========")
        self.log(f"文件数量：{len(self.batch_files)}")
        self.log(f"输出目录：{out_map[s['output_mode']]}")
        self.log(
            "处理选项："
            f"打开密码={'移除' if s['remove_password'] else '保留'}；"
            f"权限限制={'移除' if s['remove_perms'] else '保留'}；"
            f"签名={sig_map[s['sig_action']]}"
        )
        self.log("注意：处理后的副本不再具有原数字签名的有效性。")
        self.status.set("正在检查 PDF…")
        self.root.after(10, self.process_next)

    def ask_password(self, path):
        while True:
            password = simpledialog.askstring(
                "需要打开密码",
                f"请输入 PDF 打开密码：\n{os.path.basename(path)}\n\n取消则跳过此文件。",
                show="*",
                parent=self.root,
            )
            if password is None:
                return None
            try:
                with open_pdf(path, password):
                    pass
                self.log("密码验证成功。")
                return password
            except pikepdf.PasswordError:
                self.log("密码验证失败：输入密码不正确。")
                if not messagebox.askretrycancel(
                    "密码错误", "密码不正确，是否重新输入？\n取消则跳过。",
                    parent=self.root
                ):
                    return None
            except Exception as exc:
                self.log(f"密码验证异常：{type(exc).__name__}: {exc}")
                return None

    def process_next(self):
        if self.index >= len(self.batch_files):
            self.finish_batch()
            return

        path = self.batch_files[self.index]
        self.index += 1
        base_name = os.path.basename(path)
        self.status.set(
            f"处理中 ({self.index}/{len(self.batch_files)}): {base_name}"
        )
        self.log(f"\n----- [{self.index}/{len(self.batch_files)}] {base_name} -----")
        self.log(f"源文件：{path}")

        password = ""
        try:
            try:
                with open_pdf(path, ""):
                    pass
                self.log("打开检查：空密码可打开。")
            except pikepdf.PasswordError:
                self.log("打开检查：需要密码。")
                password = self.ask_password(path)
                if password is None:
                    self.skip_count += 1
                    self.log("⏭ 已跳过（未提供密码）。")
                    self.root.after(10, self.process_next)
                    return
            except Exception as exc:
                raise RuntimeError(
                    f"无法读取源 PDF：{type(exc).__name__}: {exc}"
                ) from exc

            output_dir = self._resolve_output_dir(path)
            output_path, sig_log, details = process_pdf(
                path, password, output_dir, self.settings, log_callback=self.log
            )
            self.ok_count += 1
            self.log(f"✅ 处理成功：{output_path}")
            self.log(f"签名结果：{sig_log}")
            self.log(
                f"处理完成：{format_size(details['input_size'])} → "
                f"{format_size(details['output_size'])}，"
                f"耗时 {details['elapsed']:.2f} 秒"
            )
        except pikepdf.PasswordError:
            self.fail_count += 1
            self.log("❌ 处理失败：密码验证失败。")
        except Exception as exc:
            self.fail_count += 1
            self.log(f"❌ 处理失败：{type(exc).__name__}: {exc}")
            self.log(traceback.format_exc().rstrip())

        self.root.after(10, self.process_next)

    def finish_batch(self):
        self.set_busy(False)
        elapsed = time.perf_counter() - self.batch_started_at
        total = len(self.batch_files)
        summary = (
            f"总计：{total} 个\n"
            f"成功：{self.ok_count} 个\n"
            f"失败：{self.fail_count} 个\n"
            f"跳过：{self.skip_count} 个\n"
            f"总耗时：{elapsed:.2f} 秒"
        )
        self.status.set(
            f"完成：成功 {self.ok_count}，失败 {self.fail_count}，跳过 {self.skip_count}"
        )
        self.log("========== 批量处理结束 ==========")
        for line in summary.splitlines():
            self.log(line)
        messagebox.showinfo("处理完成", summary, parent=self.root)

        # 批处理结束后保留列表，便于查看失败项；用户可手动清空。


def main():
    root = TkinterDnD.Tk() if DND_AVAILABLE else tk.Tk()
    root.withdraw()
    if not show_startup_notice(root):
        root.destroy()
        return
    root.deiconify()
    PdfCleanerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
