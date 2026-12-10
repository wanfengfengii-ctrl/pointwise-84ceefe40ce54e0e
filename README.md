# pairdeck

声学复判双盘（`B.img` / `P.img`）的崩溃安全更正库。两盘固定各 1024 页、
每页 4096 字节，仪器直读 `B.img` 得 B，按字节 `A = B XOR P` 得 A。

## API

```python
import pairdeck

deck = pairdeck.open("instrument_dir", on_half=None)
deck.replace(7, "B", raw_4096)   # 确认即持久化；另一声道逐字节保留
a, b, max_abs_diff = deck.read(7)
deck.compact()                   # 把已确认更正折叠进两张仪器盘
deck.close()
```

* `read(i)` 返回 `(A 当前页, B 当前页, 最大绝对幅差)`，幅差是对应位置
  无符号字节的 `max(|a-b|)`。
* 非法页号（越界/非整数）、非法 lane（非 `'A'/'B'`）、raw 长度不是
  4096 一律抛 `ValueError`，且不改变任何既有读数。
* 一个实例可被采录、整理、复判三个线程共用；各线程自身串行即可。

## 持久化与崩溃语义

更正先写 CRC32 保护的 WAL（`pairdeck.journal`）并 `fsync`，`replace`
返回即确认。`compact()` 逐页折叠：

1. 写入 `INTENT` 帧，内含该页两盘的完整目标内容并 `fsync`；
2. 先写各受影响盘页的前 2048 字节并 `fsync`，此时若传入 `on_half`，
   在任何后半页改写之前回调 `on_half(盘文件名, 页号)`；回调期间不持锁，
   其他线程可 `read` 同页、可 `replace` 同页并读回；
3. 再写后半页并 `fsync`，最后写 `DONE` 帧。

进程被强停后重开：悬挂的 `INTENT` 会被整页前滚，因此失答的末次更正
**整页生效或整页未生效**，不会出现半页撕裂；每次已确认更正的效果都保留。
日志尾部的撕裂帧由 CRC/长度校验识别并截断。折叠完成后日志重写回收，
仅凭两张仪器盘即可逐页直读全部当前值。

## 附加文件预算

复判盒只能在仪器目录落盘。除固定两盘外只有 `pairdeck.journal`
（回收瞬间另有一个临时文件，替换后即消失）。每条未整理的更正帧
4121 字节，故 128 KiB 预算内容纳至多 31 条未整理更正；规定工作负载
（每页更正后立即整理、演示两条更正）的实测峰值约 12 KiB，整理完成后
附加文件为 0 字节。

## 入口

* `python3 -m pairdeck_verify prepare 仪器目录 参照目录` —— 测量外造盘
  （`random.Random(714)`，页号升序，A、B 各一次 `randbytes(4096)`）。
* `python3 -m pairdeck_verify run 仪器目录 参照目录` —— 从开库前计量：
  偶数页更正 A、奇数页更正 B（原声道逐字节取反），每页更正后整理，
  再逐页核对逻辑读数与仪器直读；检查 128 KiB 附加文件与 1 MiB
  tracemalloc 峰值增量，不符即以非零状态退出。
* `python3 -m pairdeck_demo` —— 第 7 页半写暂停期间复判（幅差 36→48），
  SIGKILL 子进程后新进程重开复核 `0x33 / 0x03 / 48`。
