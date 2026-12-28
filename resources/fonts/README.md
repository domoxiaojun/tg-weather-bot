# 图表与卡片字体

全部暗色毛玻璃天气图表与卡片（逐小时温度 / 逐小时降水 / 逐日温度 / 分钟降水 / 综合天气卡 / 多城对比长图 / 潮汐曲线 / 台风路径雷达）共用的中文字体。
`services/chart_canvas.py` 中的 `discover_bundled_font_pair()` 会自动扫描本目录，按文件名里的 `Regular` / `Bold` 关键字配对；目录为空则回退到系统 Noto / Hiragino。

## 当前字体

**资源圆体 Resource Han Rounded CN** v0.990（思源黑体中国版的圆角化改造，
简体字形正确）。上游：https://github.com/CyanoHao/Resource-Han-Rounded

许可 SIL OFL 1.1，原文见 `LICENSE.md` / `OFL-License.txt`。OFL 允许子集化
与再分发；唯一的保留字体名是 Adobe 的 `Source`，`Resource Han Rounded`
不含该名，因此子集保留原名合法。

## 这是 GB2312 子集，不是完整字体

完整的 Regular + Bold 是 27MB，对一个 Telegram Bot 仓库太重。这里是
**GB2312 一二级汉字**（6763 字）+ ASCII + 常用符号的子集，共 5.6MB。

子集之外的生僻字（如「筼筜」「衢州」「亳州」「氹仔」）由 `services/chart_canvas.py` 解析主字体 OpenType `cmap` 表，实现**按字形自动分段回退**到系统 `fonts-noto-cjk`（macOS 为冬青黑体/苹方），既保持圆润主视觉又彻底避免豆腐块。容器冒烟脚本 `scripts/check_cjk_font.py` 会在每次 CI 中自动校验该回退链路。

GB2312 覆盖了实测的珲春 / 什邡 / 儋州 / 盱眙 / 涪陵 / 犍为等生僻地名字。

## 重新生成子集

换字体或需要扩大字符集时：

```bash
uv run python - <<'PY'
from fontTools import subset

gb = set()
for b1 in range(0xB0, 0xF8):
    for b2 in range(0xA1, 0xFF):
        try:
            gb.add(bytes([b1, b2]).decode("gb2312"))
        except Exception:
            pass
chars = gb | set(chr(c) for c in range(0x20, 0x7F)) | set(
    "°％%·—–～~／：，。、（）《》「」【】±℃℉　"
)
text = "".join(sorted(chars))

for weight in ("Regular", "Bold"):
    subset.main([
        f"ResourceHanRoundedCN-{weight}-full.ttf",
        f"--output-file=resources/fonts/ResourceHanRoundedCN-{weight}.ttf",
        "--text=" + text,
        "--layout-features=*", "--no-hinting", "--desubroutinize",
        "--name-IDs=*", "--glyph-names",
    ])
PY
```

需要全字符集（如要正确显示任意生僻地名）就把 `gb` 换成 GBK 全集，
体积约 10MB/字重。
