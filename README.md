# pairwise-image-format-preview

## 领域

应用开发

## 主题

多格式图片预览兼容

## 说明

解码按探测、动图按逐帧、内存按释放。

## 目录

- `web/__init__.py`
- `web/imgpreview.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_imgpreview.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
