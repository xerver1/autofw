# -*- coding: utf-8 -*-
"""适配器注册表：包名 → 适配器类。新 App 接入时在此登记。

公开仓库只带示例适配器；自用适配器按同样方式新增文件后，在这里补 import
与 ADAPTERS 登记两行即可（核心不需改动）。
"""
from .example_app import ExampleAppAdapter

ADAPTERS = {
    ExampleAppAdapter.package: ExampleAppAdapter,
}


def get_adapter(package):
    """按包名取适配器类；未登记返回 None（调用方给出“未适配”提示）。"""
    return ADAPTERS.get(package)