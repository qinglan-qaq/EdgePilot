/** 读数带单格的数据形状；页面与组件共用，避免各自复制一份类型。 */
export interface ReadoutItem {
  label: string
  value: string
  /** 单位，始终比数值小一号 */
  unit?: string
  /** 口径说明，常驻显示，不做 hover 才出现的提示 */
  note?: string
  /** 可选的测试标识，便于页面断言单格读数 */
  testid?: string
}
