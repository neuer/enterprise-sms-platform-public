/** 输入框上下空间都不足时允许弹层覆盖输入框，保留可见的日期和确认操作。 */
export const DATE_PICKER_POPPER_OPTIONS = {
  modifiers: [{ name: "preventOverflow", options: { altAxis: true, tether: false, padding: 8 } }],
}
