/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionReceipt = {
  module?: string
  entry_id?: number
  action?: string
  replacement_id?: number
  replacement_code?: string
  replacement_status?: string
  risk_id?: number
  risk_code?: string
  dispatch_id?: string
  approval_id?: number
  approval_code?: string
  approval_status?: string
  approval_conclusion?: string
  conclusion?: string
  original?: ReceiptItem | null
  current?: ReceiptItem | null
  history?: ReceiptItem[]
  recorded_at?: string
  [key: string]: unknown
}

export type ReceiptItem = {
  replacement_id: number
  replacement_code: string
  dispatch_seq?: number
  replacement_status: string
  conclusion: string
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  receipt?: ActionReceipt | null
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
