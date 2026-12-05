# -*- coding: utf-8 -*-
"""NMEA 输出收尾策略：按最终工作模式决定要恢复还是静音。"""

DEFAULT_NMEA_OUTPUTS = ('GGA', 'GSA', 'GLL', 'GSV', 'VTG', 'RMC', 'ZDA')


def mode_role(value):
    """把模式字段归一化成 base / rover / unknown。"""
    text = str(value or '').strip().lower()
    if text in ('base', '基站'):
        return 'base'
    if text in ('rover', 'mobile', '流动站', '移动站'):
        return 'rover'
    return 'unknown'


def nmea_output_keys(driver=None, fallback=None):
    """取该驱动支持的 NMEA 语义键；返回去重后的列表。"""
    names = getattr(driver, 'NMEA_OUTPUTS', None) if driver is not None else None
    if not names:
        names = fallback or DEFAULT_NMEA_OUTPUTS
    result = []
    for name in names:
        key = str(name or '').strip().upper()
        if key and key not in result and not key.startswith('RTCM'):
            result.append(key)
    return result


def resolve_nmea_finish(before_mode, target_mode, orig_rates, configured,
                        supported_keys=None):
    """计算标定收尾应采用的目标输出状态。

    关键规则：
      - 最终仍是 base：保留标定前 base 的用户配置；
      - rover/unknown → base：不把流动站 NMEA 带到基准站，全部置 0；
      - 最终 rover：只有原模式也是 rover 时才恢复原值；
      - restore 任务由调用方直接绕过本策略。
    """
    before = mode_role(before_mode)
    target = mode_role(target_mode)
    rates = dict(orig_rates or {})
    changed = [name for name in (configured or {}) if name != 'FIXRATE']
    supported = [str(name).upper() for name in
                 (supported_keys or DEFAULT_NMEA_OUTPUTS)]

    if not changed:
        return {
            'action': 'skip', 'rates': {}, 'unread': [],
            'before_mode': before, 'target_mode': target,
            'reason': '本次没有修改 NMEA 输出',
        }

    if target == 'base' and before == 'base':
        targets, unread = {}, []
        for name in changed:
            value = rates.get(name)
            if value is None:
                unread.append(name)
            else:
                targets[name] = int(value)
        return {
            'action': 'restore', 'rates': targets, 'unread': unread,
            'before_mode': before, 'target_mode': target,
            'reason': '标定前后都是基准站，恢复用户原有输出配置',
        }

    if target == 'base':
        return {
            'action': 'silence', 'rates': {name: 0 for name in supported},
            'unread': [],
            'before_mode': before, 'target_mode': target,
            'reason': ('标定前是流动站，最终切到基准站：不回放流动站 NMEA，'
                       '基准站输出全部关闭'
                       if before == 'rover' else
                       '标定前模式未读到，按基准站纯净态保守处理'),
        }

    if target == 'rover' and before == 'rover':
        targets, unread = {}, []
        for name in changed:
            value = rates.get(name)
            if value is None:
                unread.append(name)
            else:
                targets[name] = int(value)
        return {
            'action': 'restore', 'rates': targets, 'unread': unread,
            'before_mode': before, 'target_mode': target,
            'reason': '标定前后都是流动站，恢复用户原有输出配置',
        }

    return {
        'action': 'keep', 'rates': {}, 'unread': [],
        'before_mode': before, 'target_mode': target,
        'reason': '原模式与目标模式不同，无法安全推断流动站输出，保持当前值',
    }
