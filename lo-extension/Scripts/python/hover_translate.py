# -*- coding: utf-8 -*-
"""
Hover Translate · LibreOffice 扩展 —— UNO 命令与界面层

把浏览器扩展的「划词翻译」搬到 LibreOffice：
  * 选中文字 → 菜单「悬停翻译 > 翻译选中文字」，译文以灰色斜体插入选区下方
  * 划词即译：监听选区变化，选中文字后自动把译文插入下方
  * 全文双语对照：Writer 文档逐段翻译，译文插入原文下方
  * 设置：智谱 API Key、引擎策略、目标语言、单次字符上限（保存在 JSON 文件里）

菜单由 Addons.xcu 注册，入口都是本文件里的顶层函数。

说明：受部分 LibreOffice 版本（如 26.8）自绘对话框崩溃的影响，这里不再
使用 UNO 浮动面板，翻译结果直接写回文档，失败时才弹出内置消息框。
"""

import json
import os
import sys
import traceback

import uno
import unohelper

# 脚本目录加入 sys.path，确保能找到同目录的 ht_engine.py
try:
    import ht_engine
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ht_engine

from com.sun.star.awt import XCallback, XActionListener
from com.sun.star.frame import (
    XDispatchProvider,
    XNotifyingDispatch,
    DispatchResultEvent,
)
from com.sun.star.lang import XInitialization
from com.sun.star.view import XSelectionChangeListener

# 注意：com.sun.star.text / com.sun.star.sheet 里的接口在扩展注册阶段可能尚未加载，
# 因此这里不做模块级导入，改为在函数里按需导入（见 _is_text_range / _is_cell_range）。

# 自定义 URL 协议，菜单项以 vnd.workbuddy.hovertranslate:命令名 的形式调用本扩展
PROTOCOL = "vnd.workbuddy.hovertranslate"

_CTX = None
_AUTO = {"listener": None, "supplier": None, "last": "", "last_done": ""}
_JOB = {"gen": 0, "running": False, "cancel": False}

# AsyncCallback 的回调需要保持引用，避免被回收
_CALLBACKS = []


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _ctx():
    """获取 UNO 组件上下文（脚本提供者注入的上下文）。"""
    global _CTX
    if _CTX is None:
        _CTX = uno.getComponentContext()
    return _CTX


def _smgr():
    """获取服务管理器。"""
    return _ctx().getServiceManager()


def _desktop():
    """获取桌面对象（frame 容器）。"""
    return _smgr().createInstanceWithContext("com.sun.star.frame.Desktop", _ctx())


class _Callback(unohelper.Base, XCallback):
    """把普通 Python 函数包装成 UNO 异步回调。"""

    def __init__(self, fn):
        self._fn = fn

    def notify(self, data):
        try:
            self._fn()
        except Exception:
            traceback.print_exc()


class _Action(unohelper.Base, XActionListener):
    """把普通 Python 函数包装成按钮动作监听器。"""

    def __init__(self, fn):
        self._fn = fn

    def actionPerformed(self, event):
        try:
            self._fn()
        except Exception:
            traceback.print_exc()


# 保持设置对话框与其监听器引用,避免被 GC 回收
_DIALOGS = []


def _post(fn):
    """把 UI 操作推迟到主线程消息循环里执行。

    在菜单命令（同步 dispatch 调用）内部直接创建/显示窗口，或从后台线程
    更新 AWT 控件，会让部分 LibreOffice 版本直接崩溃（fail-fast）。
    AsyncCallback 可以把操作排到主线程消息循环，等当前命令返回后再执行。
    """
    try:
        callback = _smgr().createInstanceWithContext(
            "com.sun.star.awt.AsyncCallback", _ctx()
        )
        wrapper = _Callback(fn)
        callback.addCallback(wrapper, None)
        _CALLBACKS.append((callback, wrapper))
    except Exception:
        # 极旧版本没有 AsyncCallback 时退化为直接执行
        fn()


def _config_path():
    """设置文件路径：环境变量 > LibreOffice 用户配置目录 > 用户主目录。"""
    env = os.environ.get("HOVER_TRANSLATE_CONFIG")
    if env:
        return env
    folder = ""
    try:
        paths = _ctx().getByName("/singletons/com.sun.star.util.thePathSettings")
        folder = paths.UserConfig or ""
    except Exception:
        folder = ""
    # PathSettings 返回的是 file:// URL，需要转成本地路径
    if folder.startswith("file://"):
        try:
            folder = uno.fileUrlToSystemPath(folder)
        except Exception:
            folder = ""
    if not folder:
        folder = os.path.join(os.path.expanduser("~"), ".hover-translate")
    return os.path.join(folder, "hover-translate.json")


def _load_settings():
    """读取扩展设置。"""
    return ht_engine.load_settings(_config_path())


def _save_settings(settings):
    """保存扩展设置。"""
    return ht_engine.save_settings(_config_path(), settings)


def _toast(message, title="悬停翻译"):
    """弹出信息框；无界面环境（例如 --headless）退化为打印到标准输出。"""
    try:
        smgr = _smgr()
        frame = _desktop().getCurrentFrame()
        window = frame.getContainerWindow() if frame is not None else None
        toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", _ctx())
        box = toolkit.createMessageBox(window, 1, 1, title, str(message))  # INFOBOX + 确定按钮
        box.execute()
    except Exception:
        print("[hover-translate] " + str(message))


def _doc_kind(doc):
    """判断文档类型：writer / calc / impress / other。"""
    try:
        if doc.supportsService("com.sun.star.text.TextDocument") or \
                doc.supportsService("com.sun.star.text.WebDocument"):
            return "writer"
        if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
            return "calc"
        if doc.supportsService("com.sun.star.presentation.PresentationDocument"):
            return "impress"
    except Exception:
        pass
    return "other"


def _is_text_range(obj):
    """判断对象是否支持 XTextRange（用 queryInterface，比 isinstance 更可靠）。"""
    try:
        return obj.queryInterface(uno.getTypeByName("com.sun.star.text.XTextRange")) is not None
    except Exception:
        return False


def _is_cell_range(obj):
    """判断对象是否支持 XCellRange（用 queryInterface，比 isinstance 更可靠）。"""
    try:
        return obj.queryInterface(uno.getTypeByName("com.sun.star.table.XCellRange")) is not None
    except Exception:
        return False


def _text_ranges(selection):
    """把选区统一成 XTextRange 列表。

    新版 LibreOffice（Writer 24.8 起）的 controller.getSelection() 返回
    SwXTextRanges（com.sun.star.text.TextRanges），它只实现 XIndexAccess，
    要用 getByIndex 才能取出真正的 XTextRange；旧版则直接返回 XTextRange。
    """
    if selection is None:
        return []
    if _is_text_range(selection):
        return [selection]
    ranges = []
    try:
        count = selection.getCount()
    except Exception:
        return ranges
    for index in range(count):
        try:
            part = selection.getByIndex(index)
        except Exception:
            continue
        if _is_text_range(part):
            ranges.append(part)
    return ranges


def _sel_text(selection):
    """从选区对象提取纯文本：Writer 文本区间 / Calc 单元格区域 / 图形文本。"""
    if selection is None:
        return ""
    ranges = _text_ranges(selection)
    if ranges:
        texts = []
        for item in ranges:
            try:
                texts.append(item.getString() or "")
            except Exception:
                pass
        return "\n".join(texts)
    try:
        if _is_cell_range(selection):
            cells = []
            try:
                data = selection.getDataArray()
                for row in data:
                    for cell in row:
                        text = "" if cell is None else str(cell).strip()
                        if text:
                            cells.append(text)
            except Exception:
                cell = selection.getCellByPosition(0, 0)
                return cell.getString() or ""
            return " ".join(cells)
    except Exception:
        pass
    try:
        text = selection.getText()
        if text is not None:
            return text.getString() or ""
    except Exception:
        pass
    return ""


def _current_selection():
    """获取当前文档的选区文本与上下文信息，返回 (文本, 信息字典)。"""
    doc = _desktop().getCurrentComponent()
    if doc is None:
        return "", None
    try:
        controller = doc.getCurrentController()
    except Exception:
        controller = None
    if controller is None:
        return "", None
    try:
        selection = controller.getSelection()
    except Exception:
        selection = None
    if selection is None:
        return "", None
    return _sel_text(selection), {
        "doc": doc,
        "controller": controller,
        "sel": selection,
        "kind": _doc_kind(doc),
    }


# ---------------------------------------------------------------------------
# 写入文档
# ---------------------------------------------------------------------------

def _insert_into_doc(info, translated, replace=False):
    """把译文写入文档：Writer 插入到选区后一段（或替换选区），Calc 写入选区右侧单元格。"""
    if not translated or not info:
        return False
    doc = info.get("doc")
    selection = info.get("sel")
    kind = info.get("kind")
    if doc is None or selection is None:
        return False

    if kind == "writer":
        text = doc.getText()
        ranges = _text_ranges(selection)
        if not ranges:
            return False
        target = ranges[-1]
        if replace:
            text.insertString(target, translated, True)
            return True
        cursor = text.createTextCursorByRange(target.getEnd())
        text.insertControlCharacter(cursor, 0, False)  # ControlCharacter.PARAGRAPH_BREAK
        start = text.createTextCursorByRange(cursor)
        text.insertString(cursor, translated, False)
        try:
            rng = text.createTextCursorByRange(start)
            rng.gotoRange(cursor, True)
            rng.setPropertyValue("CharColor", 0x808080)   # 灰色
            rng.setPropertyValue("CharPosture", 2)        # FontSlant.ITALIC
        except Exception:
            pass
        return True

    if kind == "calc":
        if replace:
            selection.getCellByPosition(0, 0).setString(translated)
            return True
        address = selection.getRangeAddress()
        sheet = doc.getSheets().getByIndex(address.Sheet)
        sheet.getCellByPosition(address.EndColumn + 1, address.StartRow).setString(translated)
        return True

    return False


def _writer_paragraphs(doc):
    """快照正文段落列表（之后插入的译文段落不会进入这个列表）。"""
    paragraphs = []
    try:
        enum = doc.getText().createEnumeration()
        while enum.hasMoreElements():
            element = enum.nextElement()
            try:
                if element.supportsService("com.sun.star.text.Paragraph"):
                    paragraphs.append(element)
            except Exception:
                continue
    except Exception:
        pass
    return paragraphs


def _insert_paragraph_after(paragraph, translated):
    """在指定段落之后插入一段灰色斜体译文。"""
    text = paragraph.getText()
    cursor = text.createTextCursorByRange(paragraph.getEnd())
    text.insertControlCharacter(cursor, 0, False)
    start = text.createTextCursorByRange(cursor)
    text.insertString(cursor, translated, False)
    try:
        rng = text.createTextCursorByRange(start)
        rng.gotoRange(cursor, True)
        rng.setPropertyValue("CharColor", 0x808080)
        rng.setPropertyValue("CharPosture", 2)
    except Exception:
        pass
    return True


# ---------------------------------------------------------------------------
# 翻译流程
# ---------------------------------------------------------------------------

def _translate_and_insert(text, info, settings):
    """翻译选中文本并把译文插入选区下方（Writer）/右侧单元格（Calc）。

    必须在主线程调用：翻译走网络，会短暂占用界面；插入文档本身是 UNO
    文档操作，不涉及自绘窗口，因此在这些 LibreOffice 版本上是稳定的。
    """
    _JOB["gen"] += 1
    gen = _JOB["gen"]
    _JOB["running"] = True
    try:
        result = ht_engine.translate(
            text, settings.get("targetLang") or "zh-CN", settings, fast=True
        )
        if gen != _JOB["gen"]:
            return
        translated = (result.get("text") or "").strip()
        if not translated:
            _toast("没有拿到译文，请稍后再试。")
            return
        ok = False
        try:
            ok = _insert_into_doc(info, translated, False)
        except Exception:
            ok = False
        if not ok:
            # 不支持的文档类型（如 Impress）退化为消息框展示译文
            _toast("译文（当前文档类型不支持自动插入）：\n\n" + translated)
        _AUTO["last_done"] = translated
    except Exception as e:
        if gen == _JOB["gen"]:
            _toast("翻译失败：" + str(e))
    finally:
        if gen == _JOB["gen"]:
            _JOB["running"] = False


# ---------------------------------------------------------------------------
# 菜单入口
# ---------------------------------------------------------------------------

def translate_selection(*args):
    """菜单入口：翻译当前选中文字，并把译文插入选区下方。"""
    try:
        text, info = _current_selection()
    except Exception as e:
        _toast("获取选区失败：" + str(e))
        return
    if not text or not text.strip():
        _toast("请先在文档中选中要翻译的文字，再点「翻译选中文字」。")
        return
    if len(text.strip()) > int(_load_settings().get("maxChars") or 4000):
        _toast("选中文字太长，请控制在 %s 字以内。" % _load_settings().get("maxChars"))
        return
    text = text.strip()
    settings = _load_settings()
    _post(lambda: _translate_and_insert(text, info, settings))


def translate_document(*args):
    """菜单入口：Writer 全文双语对照（逐段翻译，译文插入原文下方）。"""
    try:
        _, info = _current_selection()
    except Exception:
        info = None
    doc = (info or {}).get("doc")
    if doc is None:
        _toast("请先打开一个 Writer 文档。")
        return
    if _doc_kind(doc) != "writer":
        _toast("全文双语对照目前仅支持 Writer 文本文档。")
        return

    paragraphs = _writer_paragraphs(doc)
    if not paragraphs:
        _toast("文档里没有可翻译的段落。")
        return

    settings = _load_settings()
    total = len(paragraphs)
    _JOB["gen"] += 1
    gen = _JOB["gen"]
    _JOB["running"] = True
    _JOB["cancel"] = False

    def step(index, done, failed):
        """每段翻译后把下一段排到消息循环，保持界面可响应。"""
        if _JOB["gen"] != gen or _JOB["cancel"]:
            if _JOB["gen"] == gen:
                _JOB["running"] = False
            return
        while index < total:
            paragraph = paragraphs[index]
            index += 1
            try:
                source = (paragraph.getString() or "").strip()
            except Exception:
                continue
            if len(source) < 2 or len(source) > int(settings.get("maxChars") or 4000):
                continue
            try:
                result = ht_engine.translate(
                    source, settings.get("targetLang") or "zh-CN", settings, fast=False
                )
                _insert_paragraph_after(paragraph, result.get("text", ""))
                done += 1
            except Exception:
                failed += 1
            _post(lambda: step(index, done, failed))
            return
        _JOB["running"] = False
        _toast("全文双语对照完成：共 %d 段，插入译文 %d 段，跳过/失败 %d 段。"
               % (total, done, failed))

    _post(lambda: step(0, 0, 0))


def stop_job(*args):
    """菜单入口：停止正在进行的全文翻译。"""
    _JOB["gen"] += 1
    _JOB["cancel"] = True
    _JOB["running"] = False


def toggle_auto(*args):
    """菜单入口：开启/关闭「划词即译」（选中文字后自动插入译文）。"""
    settings = _load_settings()
    enabled = not bool(settings.get("autoTranslate"))
    settings["autoTranslate"] = enabled
    _save_settings(settings)
    if enabled:
        def job():
            """挂上选区监听并提示用法。"""
            _start_auto()
            _toast("已开启划词即译。\n\n选中一段文字后，译文会自动插入到选区下方。\n"
                   "再次点击该菜单可关闭。")
        _post(job)
    else:
        _stop_auto()


def show_settings(*args):
    """菜单入口：弹出设置表单对话框（非模态），保存后立即生效。

    很多人没有顺手的 JSON 编辑器，所以优先用 VCL 表单对话框。
    26.8 上 UnoControlDialog.execute() 模态执行会立即异常返回(-1)，
    因此用 setVisible 非模态显示 + 按钮监听器处理保存/取消。
    若个别版本创建对话框失败，回退到用系统编辑器打开 JSON 配置文件。
    """
    settings = _load_settings()
    try:
        _show_settings_dialog(settings)
    except Exception:
        # 临时调试:把异常写到 Temp,便于定位
        try:
            import tempfile
            with open(os.path.join(tempfile.gettempdir(), "ht_settings_error.log"), "w", encoding="utf-8") as fh:
                fh.write(traceback.format_exc())
        except Exception:
            pass
        traceback.print_exc()
        _open_settings_file_fallback(settings)
        return


def _open_settings_file_fallback(settings):
    """回退方案：确保配置文件存在后用系统编辑器打开它。"""
    path = _config_path()
    try:
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        if not os.path.exists(path):
            _save_settings(settings)
    except Exception:
        pass
    try:
        os.startfile(path)  # 仅 Windows 支持
    except Exception:
        _toast("请手动编辑设置文件：\n" + path)


def _add_dialog_control(dialog_model, kind, name, x, y, w, h, props):
    """向对话框模型添加一个控件。

    dialog_model.createInstance 只创建控件模型、不会自动插入容器，
    必须显式 insertByName，否则 dialog.getControl 永远取不到控件。
    """
    ctrl = dialog_model.createInstance(kind)
    ctrl.Name = name
    ctrl.PositionX = x
    ctrl.PositionY = y
    ctrl.Width = w
    ctrl.Height = h
    for key, value in props.items():
        setattr(ctrl, key, value)
    dialog_model.insertByName(name, ctrl)
    return ctrl


def _show_settings_dialog(settings):
    """构建设置表单对话框并以非模态方式显示。

    26.8 上 UnoControlDialog.execute() 模态执行会立即异常返回(-1)，
    因此用 setVisible 显示后 dispatch 直接返回；保存/取消由按钮
    监听器在主线程事件循环里处理。
    对话框创建失败抛异常（由调用方回退到打开配置文件）。
    """
    smgr = _smgr()
    ctx = _ctx()
    dialog_model = smgr.createInstanceWithContext(
        "com.sun.star.awt.UnoControlDialogModel", ctx)
    dialog_model.Width = 250
    dialog_model.Height = 260
    dialog_model.Title = "悬停翻译 · 设置"
    dialog = smgr.createInstanceWithContext(
        "com.sun.star.awt.UnoControlDialog", ctx)
    # 注意:控件模型必须先全部创建完,再 setModel,否则 getControl 取不到控件

    label_x, ctrl_x = 8, 88
    label_w, ctrl_w = 76, 154
    row_h, pitch = 12, 22

    def row(i):
        """第 i 行的纵坐标。"""
        return 10 + i * pitch

    def add_label(i, text):
        """在第 i 行放一个只读标签。"""
        _add_dialog_control(
            dialog_model, "com.sun.star.awt.UnoControlFixedTextModel",
            "lbl%d" % i, label_x, row(i) + 1, label_w, row_h, {"Label": text})

    def add_edit(i, name, text):
        """在第 i 行放一个文本输入框，并返回控件模型。"""
        return _add_dialog_control(
            dialog_model, "com.sun.star.awt.UnoControlEditModel",
            name, ctrl_x, row(i), ctrl_w, 14, {"Text": text})

    def add_combo(i, name, items, current):
        """在第 i 行放一个下拉框（items 为显示名列表，current 为当前显示名）。"""
        return _add_dialog_control(
            dialog_model, "com.sun.star.awt.UnoControlComboBoxModel",
            name, ctrl_x, row(i), ctrl_w, 14,
            {"Dropdown": True, "StringItemList": tuple(items), "Text": current})

    # 引擎策略 / 显示方式 / 流式输出 的键与显示名映射
    engine_modes = [("auto", "auto · 自动（推荐）"), ("glm", "glm · 仅智谱 GLM"),
                    ("free", "free · 仅免 Key 引擎")]
    display_modes = [("bilingual", "bilingual · 双语对照"), ("replace", "replace · 覆盖原文")]
    stream_modes = [("auto", "auto · 自动"), ("on", "on · 总是流式"), ("off", "off · 从不流式")]
    lang_choices = [(code, "%s (%s)" % (ht_engine.LANG_NAME.get(code, code), code))
                    for code, _name in ht_engine.LANG_CHOICES]

    def label_of(choices, key):
        """按键取显示名，取不到时返回键本身。"""
        for k, label in choices:
            if k == key:
                return label
        return key

    add_label(0, "智谱 API Key")
    add_edit(0, "txtKey", str(settings.get("zhipuApiKey") or ""))
    add_label(1, "GLM 模型名")
    add_edit(1, "txtModel", str(settings.get("glmModel") or "glm-4-flash"))
    add_label(2, "GLM 端点(可选)")
    add_edit(2, "txtEndpoint", str(settings.get("glmEndpoint") or ""))
    add_label(3, "引擎策略")
    add_combo(3, "cmbEngine", [label for _k, label in engine_modes],
              label_of(engine_modes, str(settings.get("engineMode") or "auto")))
    add_label(4, "目标语言")
    add_combo(4, "cmbLang", [label for _k, label in lang_choices],
              label_of(lang_choices, str(settings.get("targetLang") or "zh-CN")))
    add_label(5, "显示方式")
    add_combo(5, "cmbDisplay", [label for _k, label in display_modes],
              label_of(display_modes, str(settings.get("displayMode") or "bilingual")))
    add_label(6, "流式输出")
    add_combo(6, "cmbStream", [label for _k, label in stream_modes],
              label_of(stream_modes, str(settings.get("streamOutput") or "auto")))
    add_label(7, "单次字符上限")
    add_edit(7, "txtMaxChars", str(settings.get("maxChars") or 4000))
    _add_dialog_control(
        dialog_model, "com.sun.star.awt.UnoControlCheckBoxModel",
        "chkAuto", label_x, row(8), 220, 14,
        {"Label": "划词即译（选中文字后自动翻译）",
         "State": 1 if settings.get("autoTranslate") else 0})

    # 保存 / 取消 普通按钮（监听器处理，不用 PushButtonType 的模态语义）
    _add_dialog_control(
        dialog_model, "com.sun.star.awt.UnoControlButtonModel",
        "btnOK", 45, row(9), 70, 18, {"Label": "保存"})
    _add_dialog_control(
        dialog_model, "com.sun.star.awt.UnoControlButtonModel",
        "btnCancel", 135, row(9), 70, 18, {"Label": "取消"})

    def ctrl(name):
        """按名字取对话框控件。"""
        return dialog.getControl(name)

    # 全部控件模型就绪后再绑定模型,才能取到控件
    dialog.setModel(dialog_model)

    def combo_key(choices, text):
        """把下拉框显示名映射回配置键；对不上时返回 None。"""
        for k, label in choices:
            if label == text:
                return k
        return None

    def collect():
        """从表单控件收集新设置（非法输入保留原值）。"""
        updated = dict(settings)
        updated["zhipuApiKey"] = ctrl("txtKey").getText().strip()
        updated["glmModel"] = ctrl("txtModel").getText().strip() or "glm-4-flash"
        updated["glmEndpoint"] = ctrl("txtEndpoint").getText().strip()
        for name, choices, key in (("cmbEngine", engine_modes, "engineMode"),
                                   ("cmbLang", lang_choices, "targetLang"),
                                   ("cmbDisplay", display_modes, "displayMode"),
                                   ("cmbStream", stream_modes, "streamOutput")):
            value = combo_key(choices, ctrl(name).getText())
            if value is not None:
                updated[key] = value
        try:
            updated["maxChars"] = max(100, int(ctrl("txtMaxChars").getText()))
        except Exception:
            pass  # 非法输入时保留原值
        updated["autoTranslate"] = bool(ctrl("chkAuto").getState())
        return updated

    def save_and_close():
        """「保存」回调：写回配置文件、提示并关闭对话框。"""
        _save_settings(collect())
        dialog.dispose()
        _toast("设置已保存，下次翻译时生效。")

    def close():
        """「取消」回调：直接关闭对话框，不写配置。"""
        dialog.dispose()

    ok_action = _Action(save_and_close)
    cancel_action = _Action(close)
    ctrl("btnOK").addActionListener(ok_action)
    ctrl("btnCancel").addActionListener(cancel_action)
    dialog.setVisible(True)
    # 保持引用,避免对话框与监听器被 GC 回收
    _DIALOGS.append((dialog, ok_action, cancel_action))
    # 临时调试:记录对话框已显示
    try:
        import tempfile
        with open(os.path.join(tempfile.gettempdir(), "ht_settings_error.log"), "a", encoding="utf-8") as fh:
            fh.write("dialog shown ok\n")
    except Exception:
        pass



def show_about(*args):
    """菜单入口：显示用法说明。"""
    _toast(
        "悬停翻译 · LibreOffice 1.0.3\n\n"
        "1) 选中文字 → 菜单「悬停翻译 > 翻译选中文字」，译文会以灰色斜体插入选区下方\n"
        "2) 开启「划词即译」后，选中文字会自动翻译并插入译文\n"
        "3) 「全文双语对照」把整篇 Writer 文档逐段翻译，译文插在原文下方\n"
        "4) 想用智谱 GLM 需在「设置」里填 API Key；不填则用免 Key 的 MyMemory\n"
        "5) 「停止」可中断全文翻译\n\n"
        "提示：可在 工具 > 自定义 里给这些命令绑定快捷键。"
    )


def run_selftest(*args):
    """菜单入口：翻译一句示例文本，检查引擎与网络。"""
    report = ht_engine.probe(_load_settings())
    if report.get("ok"):
        _toast("引擎正常：%s\n耗时 %s ms\n示例译文：%s" % (
            report.get("engine"), report.get("ms"), report.get("sample")))
    else:
        _toast("引擎不可用：\n" + str(report.get("message")))


# ---------------------------------------------------------------------------
# 划词即译
# ---------------------------------------------------------------------------

class _SelectionListener(unohelper.Base, XSelectionChangeListener):
    """监听文档选区变化，触发划词即译。"""

    def selectionChanged(self, event):
        try:
            _on_selection_changed()
        except Exception:
            traceback.print_exc()

    def disposing(self, source):
        global _AUTO
        _AUTO["supplier"] = None
        _AUTO["listener"] = None


def _auto_supplier():
    """当前文档控制器上的 XSelectionSupplier（没有则返回 None）。"""
    try:
        doc = _desktop().getCurrentComponent()
        controller = doc.getCurrentController() if doc is not None else None
        if controller is None:
            return None
        return controller.queryInterface(
            uno.getTypeByName("com.sun.star.view.XSelectionSupplier")
        )
    except Exception:
        return None


def _on_selection_changed():
    """选区变化后自动翻译并插入译文（在主线程事件里执行，不使用轮询线程）。"""
    if _JOB["running"]:
        return
    text, info = _current_selection()
    text = (text or "").strip()
    if not text or len(text) < 2:
        _AUTO["last"] = ""
        return
    if text == _AUTO["last"] or text == _AUTO["last_done"]:
        return
    _AUTO["last"] = text
    settings = _load_settings()
    if len(text) > int(settings.get("maxChars") or 4000):
        return
    _AUTO["last_done"] = text
    _post(lambda: _translate_and_insert(text, info, settings))


def _start_auto():
    """把划词即译的监听器挂到当前文档上（已挂则忽略）。"""
    supplier = _auto_supplier()
    if supplier is None:
        return
    if _AUTO["supplier"] is not None and _AUTO["listener"] is not None:
        try:
            _AUTO["supplier"].removeSelectionChangeListener(_AUTO["listener"])
        except Exception:
            pass
    listener = _SelectionListener()
    try:
        supplier.addSelectionChangeListener(listener)
        _AUTO["supplier"] = supplier
        _AUTO["listener"] = listener
        _AUTO["last"] = ""
        _AUTO["last_done"] = ""
    except Exception:
        traceback.print_exc()


def _stop_auto():
    """移除划词即译的选区监听器。"""
    supplier = _AUTO.get("supplier")
    listener = _AUTO.get("listener")
    if supplier is not None and listener is not None:
        try:
            supplier.removeSelectionChangeListener(listener)
        except Exception:
            pass
    _AUTO["supplier"] = None
    _AUTO["listener"] = None


# ---------------------------------------------------------------------------
# 开发/验证入口（不进菜单，供无界面自动化检查）
# ---------------------------------------------------------------------------

def _dev_selftest(*args):
    """验证用：检查脚本注册、配置路径与翻译引擎，返回 JSON 字符串（无界面）。"""
    report = {"ok": True, "config": _config_path()}
    try:
        settings = _load_settings()
        report["settings"] = {
            "targetLang": settings.get("targetLang"),
            "engineMode": settings.get("engineMode"),
            "hasKey": bool(str(settings.get("zhipuApiKey") or "").strip()),
        }
        result = ht_engine.translate("Hello, world.", "zh-CN", settings, fast=True)
        report["engine"] = result.get("engine")
        report["translated"] = result.get("text")
    except Exception as e:
        report["ok"] = False
        report["error"] = str(e)
    return json.dumps(report, ensure_ascii=False)


def _dev_doc_test(*args):
    """验证用：在临时 Writer 文档中验证选区取词与译文插入，返回 JSON 字符串。"""
    ctx = _ctx()
    smgr = _smgr()
    desktop = smgr.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
    hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue")
    hidden.Name = "Hidden"
    hidden.Value = True
    doc = desktop.loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))
    try:
        # 构造两段真实段落（段落间隔用 PARAGRAPH_BREAK，而不是换行符）
        text = doc.getText()
        cursor = text.createTextCursor()
        text.insertString(cursor, "Hello world.", False)
        text.insertControlCharacter(cursor, 0, False)
        text.insertString(cursor, "This is a second paragraph.", False)

        # 场景一：选中第一段，把译文插入到下一段
        first = text.createTextCursor()
        first.gotoStart(False)
        first.gotoEndOfParagraph(True)
        selected = _sel_text(first)
        inserted = _insert_into_doc(
            {"doc": doc, "controller": doc.getCurrentController(), "sel": first, "kind": "writer"},
            "你好，世界。", False
        )
        after_insert = text.getString()

        # 场景二：重新选中第一段，把原文替换成译文
        second = text.createTextCursor()
        second.gotoStart(False)
        second.gotoEndOfParagraph(True)
        replaced_selection = _insert_into_doc(
            {"doc": doc, "controller": doc.getCurrentController(), "sel": second, "kind": "writer"},
            "替换后的第一段", True
        )
        final_text = text.getString()

        ok = (
            selected.strip() == "Hello world."
            and inserted and replaced_selection
            and "你好，世界。" in final_text
            and "This is a second paragraph." in final_text
            and "替换后的第一段" in final_text
        )
        return json.dumps({
            "ok": ok,
            "selection": selected,
            "inserted": inserted,
            "replaced": replaced_selection,
            "after_insert": after_insert,
            "final_text": final_text,
        }, ensure_ascii=False)
    finally:
        try:
            doc.close(False)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# UNO 组件注册：协议处理器（菜单项的 URL 由它分发）
# ---------------------------------------------------------------------------

# 命令名 -> 处理函数
COMMANDS = {
    "translate_selection": translate_selection,
    "toggle_auto": toggle_auto,
    "translate_document": translate_document,
    "stop_job": stop_job,
    "show_settings": show_settings,
    "run_selftest": run_selftest,
    "show_about": show_about,
    "_dev_selftest": _dev_selftest,
    "_dev_doc_test": _dev_doc_test,
}


class HoverTranslateHandler(unohelper.Base, XInitialization, XDispatchProvider, XNotifyingDispatch):
    """把自定义协议 URL（vnd.workbuddy.hovertranslate:命令名）分发到本模块的函数。"""

    def __init__(self, ctx):
        self.ctx = ctx
        self.frame = None

    def initialize(self, args):
        """框架初始化时记下所属 frame（可为空）。"""
        if args:
            try:
                self.frame = args[0]
            except Exception:
                self.frame = None

    def queryDispatch(self, url, targetFrameName, searchFlags):
        """只接管本扩展的协议(UNO 的 URL.Protocol 带结尾冒号,比较前统一去掉)。"""
        try:
            if (url.Protocol or "").rstrip(":") == PROTOCOL:
                return self
        except Exception:
            pass
        return None

    def queryDispatches(self, requests):
        """批量查询，逐个返回自身或空。"""
        return tuple(
            self.queryDispatch(request.FeatureURL, request.FrameName, request.SearchFlags)
            for request in requests
        )

    def addStatusListener(self, listener, url):
        pass

    def removeStatusListener(self, listener, url):
        pass

    def dispatch(self, url, args):
        """执行命令（菜单点击走这里）。"""
        self._run(url)

    def dispatchWithNotification(self, url, args, listener):
        """执行命令并回报结果状态。"""
        state = 0  # com.sun.star.frame.DispatchResultState.SUCCESS
        result = None
        try:
            result = self._run(url)
        except Exception:
            state = 1  # FAILURE
            traceback.print_exc()
        if listener is not None:
            try:
                event = DispatchResultEvent()
                event.Source = self
                event.State = state
                event.Result = result
                listener.dispatchFinished(event)
            except Exception:
                pass

    def _run(self, url):
        """按 URL 里的路径（命令名）调用对应函数。"""
        name = ""
        try:
            name = (url.Path or "").lstrip("/")
        except Exception:
            name = ""
        command = COMMANDS.get(name)
        if command is None:
            _toast("未知命令：" + str(name))
            return None
        return command()


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(
    HoverTranslateHandler,
    "com.workbuddy.hovertranslate.Handler",
    ("com.sun.star.frame.ProtocolHandler",),
)
