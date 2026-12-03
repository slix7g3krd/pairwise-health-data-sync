# pairwise-health-data-sync

## 领域

应用开发

## 主题

健康数据读写与去重

## 说明

分桶按原始时区、去重按数据指纹、合并按来源优先级。

## 目录

- `mobile/__init__.py`
- `mobile/healthsync.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_healthsync.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
