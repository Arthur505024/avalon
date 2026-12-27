"""Test-writing rules every builder prompt carries (they stop the time bombs the nightly clock-shift job keeps finding)."""
RULES = ('Rules for writing tests: (1) never read the real clock in tests: pin or inject time; '
         '(2) no fixed calendar dates in test data: use times relative to a pinned now; '
         '(3) wait on state, not on sleep.')
RULES_ZH = ('寫測試的規則:(1) 測試不讀真實時鐘,時間要釘住或注入;'
            '(2) 測試資料不寫死日曆日期,用相對於釘住的 now 的時間;'
            '(3) 等狀態不等睡眠,不用 sleep 湊時間。')


def rules(lang):
    """The same rules in the work language (Chinese for zh-*, otherwise English)."""
    return RULES_ZH if str(lang).lower().startswith('zh') else RULES
