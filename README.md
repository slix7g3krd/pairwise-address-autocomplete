# pairwise-address-autocomplete

## 领域

应用开发

## 主题

收货地址补全与级联校验

## 说明

解析按分词、级联按父级、校验按区划码。

## 目录

- `fullstack/__init__.py`
- `fullstack/address.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_address.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
