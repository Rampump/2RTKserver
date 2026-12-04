# -*- coding: utf-8 -*-
"""如般微 M216Q / M210Q 驱动（千寻 QX 协议平台）。

命令来源：docs/qianxun-qx-m216q-commands.zh.md（PDF 原文见用户提供的
《双频高精度单北斗定位模块数据接口通信协议（m216q_m210q）》V1.74，
文档元数据 /Author=Qianxun、/Title=千寻步光_数据接口协议_V1.74）。

**本驱动只读，不做标定写入。** 理由：

 1. 现场实测的 M216Q 输出协议掩码是 `h00000003`（QX + NMEA），
    RTCM3.2 位（bit2）没开 —— **当前**停在流动站状态、不播差分。
    注意区分「能力」与「当前配置」：文档 §2.1.32 的 `$QXCFGMODE` 支持
    0=BASE（固定坐标 / TW 自主优化），附录 §5.2.1 明列基站可输出
    1005 + MSM4（或切 MSM5），所以这块模组**具备基准站能力**，
    只是现在没启用。扫描器判 `class=gnss` 描述的是当前状态（没收到 RTCM），
    不是它的能力上限。
 2. QX 协议文档的写命令（`$QXCFGMODE` / `$QXCFGMSG` / `$QXCFGSAVE` /
    `$QXCFGPRT` 等）没有一块真机验证过效果（写后是否立刻生效、要不要
    SAVE、重启后是否保留）。写错会改掉用户模块的配置，所以一律不实现；
    本驱动按「只读 + 仅测量」选型，ROLE 定为 rover。将来若要开放基站能力，
    文档依据已充分，补写命令时再改成 dual。
 3. CMD 表里仍然收录这些写命令的**读**版本和天线/星座/动态查询，
    供「读取模块信息」的诊断报告展示；写操作走基类默认实现，
    返回明确的「不支持」而不是抛异常。

命令格式（§1.1）：`$<消息名>,<参数>*<CS>\r\n`，CS 是 `$` 与 `*` 之间
所有字节的 XOR。文档给的校验和原样抄进 CS_EXPECT，下发前自检。
"""
import logging

from .base import BaseDriver
from .driver_manager import register

# ==================== 命令表（语义键 → 命令体） ====================
# 只用**查询**命令：所有条目都能在真机上拿到应答（2026-12-04 本机 COM14 验证）。
# 写命令（QXCFGRST / QXCFGSLEEP / QXCFGSAVE / QXCFGPRT 的写形式 / QXCFGMODE 等）
# 故意不收录 —— 命令外置铁律：流程层拿不到的键就不可能误发。
CMD = {
    'identify':     'QXMONVER',      # §2.1.2.1 版本查询
    'get_port':     'QXCFGPRT,0',    # §2.1.5.1 查询当前串口配置（Type=0 + 空 PortID）
    'get_antenna':  'QXANTSTAT',     # §2.1.17.1 查询天线检测状态
    'get_gnss':     'QXCFGGNSS',     # §2.1.6.1 查询 GNSS 工作系统
    'get_dyn':      'QXCFGDYN',      # §2.1.14.1 查询动态配置
}

# 文档附录/示例里给过校验和的无参命令，用于下发前自检（§1.1 的 CS 算法）。
CS_EXPECT = {
    'identify':    '04',
    'get_port':    '01',
    'get_antenna': '40',
    'get_gnss':    '42',
    'get_dyn':     '18',
}

# 查询应答的字段口径（实测 2026-12-04 / COM14）：
#   $QXMONVER,MC280A -02,BG1101V4.06.33,1.0,44140663816*08
#       fields[0] = PN（产品型号/批次），可能是 "MC280A -02"（注意中间有空格）
#       fields[1] = 软件版本 "BG1101V4.06.33"
#       fields[2] = 硬件版本 "1.0"
#       fields[3] = SN
#   $QXCFGPRT,0,0,,115200,h00000005,h00000003*1C
#       fields[3] = 波特率；fields[4] = 输入协议掩码；fields[5] = 输出协议掩码
#   掩码 bit0=QX 自定义、bit1=NMEA、bit2=RTCM3.2、bit4=debug
#   $QXANTSTAT,0*5C        0=正常 1=短路 2=开路
#   $QXCFGGNSS,h2F,h09,... GPS/BDS/GAL/GLO/IRNSS/QZSS 开，SBAS/L-band 关
#   $QXCFGDYN,0,0*18       Type=0 车载、静态阈值关闭

# 全部写能力关闭：没有一条写命令经过真机验证，前端必须把写操作灰掉。
CAPS = {
    'dual_mode': False,
    'set_mode': False,
    'svin': False,
    'svin_has_status': False,
    'fixed': False,
    'ant_info': False,
    'ant_delta': False,
    'msg_rate': False,
    'rtcm_out': False,
    'err3': False,
    'factory_reset': False,
}

# 官方 §2.1.5.2 列出的合法 UART 波特率（原文照抄，不扩展）。
BAUDS = (9600, 19200, 38400, 57600, 115200, 230400, 460800,
         512000, 750000, 921600, 1000000, 1280000)
# 探测顺序：实测出货档 115200 打头，其余按常见度降序。
PROBE_BAUDS = (115200, 460800, 921600, 230400, 57600, 38400, 19200, 9600)
DEFAULT_BAUD = 115200
BAUD_READ_KEY = 'get_port'

# 固件串前缀：`$QXMONVER` 第二个字段是软件版本 `BG1101V4.06.33`。
# 用固件串而不是 PN 认领，因为 PN 随批次变（文档示例 MC282A-00 / 实测 MC280A -02），
# 固件前缀才是这块平台的稳定标识。
MATCH_PREFIX = 'BG1101'


@register
class RebornQXDriver(BaseDriver):
    """如般微 M216Q / M210Q（千寻 QX 平台）——只读识别 + 仅测量。"""

    MODEL_KEY = 'reborn_m216q'
    DISPLAY_NAME = '如般微 M216Q（千寻 QX 平台）'
    # 必须与 scanner._resolve_vendor() 的写法一致（vendor_key 归一化后比较）。
    VENDOR = '如般微（千寻平台）'
    MATCH_PREFIX = MATCH_PREFIX
    # 按「只读 + 仅测量」的选型定为流动站；模组本身有基站能力（见文件头说明），
    # 但开启它要下发未经真机验证的写命令，不在本驱动范围内。
    ROLE = 'rover'
    DUAL_MODE = False
    PASSIVE = False
    CAPS = CAPS
    CMD = CMD
    CS_EXPECT = CS_EXPECT
    BAUDS = BAUDS
    PROBE_BAUDS = PROBE_BAUDS
    DEFAULT_BAUD = DEFAULT_BAUD
    BAUD_READ_KEY = BAUD_READ_KEY

    # ==================== 识别与信息 ====================
    def detect(self):
        """§2.1.2：用 `$QXMONVER` 应答的软件版本前缀认领。

        为什么不用 `$QXATT`/`$QXDRS` 主动语句：那是 DR 数据，模块上电后
        可能要几秒才吐第一条，而识别阶段只有 2 秒超时；查询命令当场就有应答。
        """
        ok, message, data = self.request('identify')
        if not ok:
            return False, message, data

        fields = data.get('fields') or []
        if len(fields) < 2:
            return False, f'QXMONVER 应答字段不足：{message}', {
                'error': 'bad_reply', 'raw': data.get('raw', '')}
        firmware = (fields[1] or '').strip()
        if not firmware.upper().startswith(self.MATCH_PREFIX):
            return False, f'软件版本 {firmware or "(空)"} 不属于 {self.DISPLAY_NAME}', {
                'firmware': firmware, 'error': 'prefix_mismatch'}

        return True, f'识别到 {firmware}', {
            'firmware': firmware,
            'pn': (fields[0] or '').strip(),
            'hw_version': (fields[2] or '').strip() if len(fields) > 2 else '',
            'sn': (fields[3] or '').strip() if len(fields) > 3 else '',
            'model_key': self.MODEL_KEY,
        }

    def info(self):
        """型号/固件/SN + 已验证的只读查询；单项失败不影响整体。"""
        ok, message, data = self.detect()
        if not ok:
            return False, message, data

        result = dict(data)
        result['model_key'] = self.MODEL_KEY
        result['display_name'] = self.DISPLAY_NAME
        result['sn_source'] = 'qxmonver' if result.get('sn') else ''
        result['build_date'] = ''
        result['uniq_id'] = ''
        result['mode'] = 'unknown'      # 本驱动不实现 get_mode
        result['caps'] = dict(self.CAPS)

        # ---- 串口配置：波特率 + 输入/输出协议掩码 ----
        ok_port, _msg, port_data = self.request('get_port')
        if ok_port:
            fields = port_data.get('fields') or []
            if len(fields) > 3 and fields[3].isdigit():
                result['uart_baud'] = int(fields[3])
            if len(fields) > 4:
                result['in_proto_mask'] = fields[4]
            if len(fields) > 5:
                result['out_proto_mask'] = fields[5]
        else:
            result['uart_error'] = _msg

        # ---- 天线状态 ----
        ok_ant, _msg, ant_data = self.request('get_antenna')
        if ok_ant:
            fields = ant_data.get('fields') or []
            if fields:
                result['antenna_status'] = {
                    '0': '正常', '1': '短路', '2': '开路'}.get(fields[0].strip(), fields[0])
        else:
            result['antenna_error'] = _msg

        # ---- GNSS 星座 / 动态配置：诊断报告展示用 ----
        for key, field in (('get_gnss', 'gnss_config'), ('get_dyn', 'dyn_config')):
            got, _m, d = self.request(key)
            if got:
                result[field] = d.get('fields') or []
            else:
                result[field + '_error'] = _m

        logging.info(f'{self.DISPLAY_NAME} 信息读取完成：SN={result.get("sn") or "(空)"}')
        return True, message, result

    def read_uart(self, port=None):
        """给服务层的 `_read_uart()` 用；返回与 Quectel 驱动同形的字典。"""
        ok, message, data = self.request('get_port')
        if not ok:
            return False, message, data
        fields = data.get('fields') or []
        uart = {'baud': None}
        if len(fields) > 3 and fields[3].isdigit():
            uart['baud'] = int(fields[3])
        if len(fields) > 5:
            bits = fields[5]
            try:
                mask = int(bits, 16) if bits.lower().startswith('h') else int(bits)
            except ValueError:
                mask = 0
            uart['rtcm_out'] = bool(mask & 0x04)
        return True, message, uart
