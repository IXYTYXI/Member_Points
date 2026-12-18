"""会话内容存档 C SDK 封装相关异常。"""


class FinanceSDKError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


class FinanceSDKInitError(FinanceSDKError):
    pass


class FinanceSDKGetChatDataError(FinanceSDKError):
    pass


class FinanceSDKDecryptError(FinanceSDKError):
    pass


class FinanceSDKGetMediaError(FinanceSDKError):
    pass
