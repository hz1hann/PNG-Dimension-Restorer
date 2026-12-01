# PNG-Dimension-Restorer 1.00

本工具灵感来源于`AabyssZG/Deformed-Image-Restorer`，感谢开源！

做题时发现有的题没法用`Deformed-Image-Restorer`直出，甚至`pngcheck`都没法发现错误，遂Vibe Coding了一个小工具，适用面可能有点窄，有什么改进建议都可以提！

AI时代可能没多少人再去古法找工具了，就连这个工具本身也是没什么技术含量的AI直出。不过既然你找到这里了，就希望你用得开心。

以下内容均为AI生成。

用于检测并恢复 **IHDR 宽高被篡改，但 IDAT 像素流仍保留原始扫描行** 的 PNG。

它与 `Deformed-Image-Restorer` 的侧重点不同：

- 旧工具主要利用 IHDR 的旧 CRC 反推原始宽高；
- 本工具检查 IHDR 声明尺寸与 IDAT 解压后的实际扫描行长度是否一致；
- 即使篡改者已经重算了 IHDR CRC，本工具仍可以发现高度/宽度不一致；
- 对 `pngcheck` 返回 “No errors detected”、`zsteg`、`binwalk` 和
  `exiftool` 都没有结果的情况尤其有效。

## 检测原理

非隔行 PNG 每行数据由以下部分组成：

```text
1 字节滤波类型 + 行像素数据
```

因此，对于本工具支持的常见 PNG：

```text
单行跨度 = 1 + ceil(宽度 × 通道数 × 位深 / 8)
应有解压长度 = 高度 × 单行跨度
```

如果 IDAT 实际解压长度大于该值，并仍能整除为完整扫描行，就说明压缩流中
保留了 IHDR 声明范围之外的像素。工具还会枚举其他合法宽高，并检查每个
候选尺寸下所有行首的滤波类型是否都在 `0~4` 之间。

当宽高同时被修改、数学上出现多个候选时，工具会还原各候选图像，并计算
相邻像素与相邻行的平均绝对差。正确宽高形成的图像通常更连续；错误宽高会把
扫描行切错位置，产生明显更高、接近随机纹理的评分。

## 环境

- Python 3.8 或更高版本
- 仅使用 Python 标准库，不需要 Pillow

## 使用方法

以下命令默认在项目根目录执行。示例输入统一使用相对路径 `.\input.png`。

也可以把一个 PNG 拖到 `拖入图片自动修复.bat` 上。启动器会读取
Windows `py -3` 或 `python`，并自动执行 `restore`。恢复文件默认生成在
原图旁。

### 1. 只检查

```powershell
python .\PNG-Dimension-Restorer.py check .\input.png
```

检查结果示例：

```text
IHDR：W x H
按 IHDR 应有像素流：声明长度 字节
IDAT 实际解压为：实际长度 字节
按当前宽度可解释为 N 个完整扫描行，比声明高度多/少 D 行
```

当仅高度字段发生变化时，工具会把实际行数对应的尺寸列为高优先级候选。

### 2. 自动恢复

```powershell
python .\PNG-Dimension-Restorer.py restore .\input.png
```

默认输出到原图旁：

```text
input_restored.png
```

也可指定输出路径：

```powershell
python .\PNG-Dimension-Restorer.py restore .\input.png `
    -o .\output\input_fixed.png
```

工具只修改 IHDR 中的宽高，并重新计算 IHDR CRC，不重新压缩或重新编码像素，
因此不会损失原图像素。

### 3. 手动指定宽高

当候选不唯一，或已知原始尺寸时：

```powershell
python .\PNG-Dimension-Restorer.py set .\input.png `
    --width ORIGINAL_WIDTH --height ORIGINAL_HEIGHT
```

请把 `ORIGINAL_WIDTH` 和 `ORIGINAL_HEIGHT` 替换为实际整数。

若指定尺寸与 IDAT 扫描流长度不一致，工具默认拒绝输出。确认有特殊需求时，
可以追加：

```powershell
--allow-mismatch
```

### 4. 批量检查目录

```powershell
python .\PNG-Dimension-Restorer.py batch .\samples `
    --output-dir .\restored
```

## 支持范围

自动宽高推断支持：

- 非隔行 PNG；
- 灰度、RGB、调色板、灰度 Alpha、RGBA；
- PNG 标准位深；
- 高度被截短；
- 宽度被截短；
- 宽高同时被修改，但原始 IDAT 扫描流仍完整保留。

以下情况不能仅靠 IDAT 长度可靠恢复：

- Adam7 隔行 PNG：工具只做基础检查，建议手动确认尺寸；
- 图片被重新编码或重新压缩：原始隐藏行已被丢弃，无法从新文件恢复；
- IDAT 本身被裁切或损坏；
- 多个候选宽高在数学上都完整合法，且滤波类型都正常。

最后一种情况下，工具会报告候选而不是盲目选择，可配合预览或 `set` 手动确认。

## 与常规工具的关系

| 工具 | 能力 |
|---|---|
| `pngcheck` | 检查分块、CRC、zlib 流；部分尺寸篡改可能仍报 No errors |
| `identify -verbose` | 新版本 ImageMagick 可报 `IDAT: Too much image data` |
| `zsteg` / StegSolve | 检查已解码像素的通道和位平面，看不到额外扫描行 |
| `binwalk` | 查找附加文件，不检查 IHDR 与扫描行数量是否一致 |
| 本工具 | 直接核对解压长度、枚举合法几何、重写宽高和 IHDR CRC |

建议流程：

```text
pngcheck / identify
        ↓
本工具 check
        ↓
restore 或 set
```
