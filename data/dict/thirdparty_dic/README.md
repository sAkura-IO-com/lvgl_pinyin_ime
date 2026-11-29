# 第三方词库放置目录

**本项目不附带第三方词库。** 词库的版权/许可归各自作者所有，不适合随仓库分发，
所以这里只留一个空目录和一键导入脚本。

需要更大的词表（更新更快的口语词、网络新词、专业术语）时：

1. 自行下载你**有权使用**的第三方词库，放进本目录；
2. 执行一键导入/合并脚本：

```powershell
cd <仓库根目录>
python tools\import_thirdparty_dict.py
```

脚本会把这些词库转换成项目的词表格式、合并进内置词表，并重新生成
`data/dict/dict_pinyin.dat` —— **下次 `idf.py build` 就会把这份合并后的词库编进固件**
（内嵌词库，`LV_PINYIN_IME_EMBED_DICT` 默认开启），也可以烧到 `dict` 分区。

---

## 放什么

| 格式 | 说明 |
| --- | --- |
| `*.dict.yaml` / `*.yaml` | **Rime 词库**（推荐）。rime-ice / 雾凇拼音、万象拼音、白霜拼音等都在用这种格式 |
| `*.txt` | 极简格式，自己手写的词表：每行 `词<TAB>拼音[<TAB>权重]`，拼音用空格分隔 |

Rime 词库的正文长这样（词、拼音、权重，Tab 分隔）：

```
# Rime dictionary
---
name: luna_pinyin.xxx
version: "1"
sort: by_weight
...

你好	ni hao	1200
中文	zhong wen	980
输入法	shu ru fa	760
```

- 拼音可以带声调（`ni3 hao3`），脚本会去掉声调；`ü` 会统一成 `v`（和内置词表一致）
- YAML 头、注释、`import_tables` 会被忽略：**本目录下的所有 `*.dict.yaml` 会被整体读入**，
  所以像 rime-ice 那样拆成 `8105 + base + others` 的一组文件，直接全放进来即可
- 重复条目按（词 + 拼音）去重，权重高的保留

## 下载去哪找

- [rime-ice（雾凇拼音）](https://github.com/iDvel/rime-ice) — `cn_dicts/` 下的 `*.dict.yaml`，更新最勤
- [万象拼音](https://github.com/amzxyz/rime-wanxiang)
- [白霜拼音](https://github.com/gaboolic/rime-frost)
- 其他 Rime 方案的 `*.dict.yaml` 同样可用

**授权请自行核对**：每个仓库的 LICENSE 不同（MIT / GPL / CC 系列都有），
商用或再分发前务必确认；本目录里的文件不会被提交（见仓库根 `.gitignore`）。

## 一键导入做了什么

`tools/import_thirdparty_dict.py`：

1. 解析所有第三方条目，规范化拼音（小写、去声调、`ü→v`）；
2. 丢掉引擎存不下的条目并打印原因：非汉字、超过 4 个字、音节数≠字数、
   单音节超过 6 个字母、拼音为空；
3. **词频映射**：把第三方权重按"同字数的内置词频分布"做分位数映射 —— 否则
   Rime 的 1–100 和内置的 100–4 800 000 两个量纲一混，导入词会整体挤到第一页；
4. 按（词 + 拼音）合并；**内置词条优先**，新词追加到词表尾部；
5. 写出 `generated/rawdict_merged_utf16.txt` 与扩展字集
   `generated/valid_utf16_ext.txt`（新词带来的新汉字会加进去）；
6. 调用 `tools/gen_dict.py --raw ... --valid ...` 重新生成
   `data/dict/dict_pinyin.dat`（`--no-generate` 可跳过）。

常用参数：

```powershell
python tools\import_thirdparty_dict.py --dry-run   # 只统计，不写文件
python tools\import_thirdparty_dict.py --fonts     # 顺带重建字体（新汉字需要）
python tools\import_thirdparty_dict.py --dir D:\dicts\rime-ice\cn_dicts
```

## 新汉字要重做字体（最常见的坑）

词库能编进去 ≠ 屏幕画得出来。新词里出现内置字体没有的字时，候选会显示成方框：

```powershell
python tools\import_thirdparty_dict.py --fonts
```

等价于按合并后的词表重跑 `gen_charset.py --extra-scan generated/rawdict_merged_utf16.txt`
和 `gen_font.py`（要几分钟）。想确认覆盖情况，看
`generated/font_coverage_report.txt` 里的 `engine characters this font lacks: 0`。

## 词库怎么进固件

| 方式 | 操作 |
| --- | --- |
| 内嵌（默认，推荐） | 直接 `idf.py build` —— CMake 把 `data/dict/dict_pinyin.dat` 链进应用 |
| `dict` 分区 | `tools\flash_dict.ps1 -Port COM5 -Dict`（分区 1.5 MB，当前约 1.02 MB 起） |

容量提示：一条词约 8 字节，`dict` 分区 `0x180000`（1 572 864 B）在 1.02 MB 词库上
还剩约 490 KB，大致能再加六万条；真要更多就改
[`partitions/ime_16mb.csv`](../../../partitions/ime_16mb.csv)。

## 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| `no dictionary found` | 本目录是空的；先放入 `*.dict.yaml` |
| 导入后候选顺序很怪 | 词频量纲被压平了；确认没有手动改过 `generated/rawdict_merged_utf16.txt` |
| 新词里有方框 | 没重建字体，见上一节 |
| 词条被丢掉 | 看脚本打印的丢弃统计：超 4 字、音节数不符、含非汉字 |
| 设备上还是旧词 | 没重新 `idf.py build`（内嵌）或没烧分区 |
