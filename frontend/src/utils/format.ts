/**
 * 展示层的格式化工具。
 *
 * 只做「给人看」的转换，不参与业务判断。
 */

/**
 * 把毫秒数排成读者一眼能估量的大小。
 *
 * 规则：不足 1 秒仍用 ms（精确、不损失信息）；达到 1 秒改用 s，
 * 最多两位小数并去掉末尾的 0。
 *
 * 例：`980` → `980ms`；`1000` → `1s`；`1234` → `1.23s`；`11024` → `11.02s`。
 */
export function formatDuration(ms: number | null | undefined): string {
  const value = Math.max(0, Math.round(Number(ms) || 0))
  if (value < 1000) return `${value}ms`
  return `${(value / 1000).toFixed(2).replace(/\.?0+$/, '')}s`
}
