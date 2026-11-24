"""审查页的前端资源包（模板与静态文件）。

能被 ``importlib.resources`` 找到的独立包，是为了让资源按包相对路径加载，
不依赖进程的 cwd —— 本轮不打包，但这条为将来的 wheel / pywebview 留门。
"""
