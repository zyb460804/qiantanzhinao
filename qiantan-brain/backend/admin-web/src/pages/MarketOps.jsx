import { useCallback, useEffect, useState } from 'react'
import { Badge, Button, Card, Descriptions, Input, Modal, Table, Tabs, Tag } from 'antd'
import { SafetyCertificateOutlined, FileProtectOutlined } from '@ant-design/icons'
import PageHeader from '../components/PageHeader'
import EmptyState, { ErrorState } from '../components/EmptyState'
import api from '../api/client'

const resultTone = { pass: 'green', warn: 'orange', fail: 'red' }
const resultLabel = { pass: '合格', warn: '整改', fail: '不合格' }

function InspectionsTable() {
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  // 错误态与空态分离：接口挂掉时如实显示「加载失败 + 重试」，不用「暂无巡检记录」
  // 冒充（市场方会误判无巡检安排）
  const [error, setError] = useState(null)
  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.get('/market-ops/inspections')
      setItems(res?.data ?? res ?? [])
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])
  useEffect(() => {
    fetchData()
  }, [fetchData])

  if (error) return <ErrorState message={error} onRetry={fetchData} />

  return (
    <Table
      rowKey="id"
      loading={loading}
      dataSource={items}
      size="middle"
      pagination={{ pageSize: 8, showSizeChanger: false }}
      locale={{ emptyText: <EmptyState description="暂无巡检记录" /> }}
      columns={[
        { title: '巡检类型', dataIndex: 'inspection_type', key: 't', render: (v) => <strong>{v}</strong> },
        { title: '检查方', dataIndex: 'inspector', key: 'by' },
        {
          title: '结果',
          dataIndex: 'result',
          key: 'r',
          filters: [
            { text: '合格', value: 'pass' },
            { text: '整改', value: 'warn' },
            { text: '不合格', value: 'fail' },
          ],
          onFilter: (v, r) => r.result === v,
          render: (v) => <Tag color={resultTone[v] || 'default'}>{resultLabel[v] || v}</Tag>,
        },
        { title: '备注', dataIndex: 'notes', key: 'n', ellipsis: true },
        {
          title: '时间',
          dataIndex: 'inspected_at',
          key: 'at',
          render: (v) => (v ? v.slice(0, 16).replace('T', ' ') : '—'),
        },
      ]}
    />
  )
}

function ComplaintsTable() {
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [resolving, setResolving] = useState(null)
  const [resolution, setResolution] = useState('')
  const [submitting, setSubmitting] = useState(false)

  // 错误态与空态分离：接口挂掉时如实显示「加载失败 + 重试」，不用「暂无投诉工单」冒充
  const [error, setError] = useState(null)
  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.get('/market-ops/complaints')
      setItems(res?.data ?? res ?? [])
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [])
  useEffect(() => {
    fetchData()
  }, [fetchData])

  const submitResolve = async () => {
    if (!resolution.trim()) return
    setSubmitting(true)
    try {
      await api.put(`/market-ops/complaints/${resolving.id}/resolve`, { resolution: resolution.trim() })
      setResolving(null)
      setResolution('')
      fetchData()
    } catch {
      /* 错误提示由 api client 统一处理 */
    } finally {
      setSubmitting(false)
    }
  }

  if (error) return <ErrorState message={error} onRetry={fetchData} />

  return (
    <>
      <Table
        rowKey="id"
        loading={loading}
        dataSource={items}
        size="middle"
        pagination={{ pageSize: 8, showSizeChanger: false }}
        locale={{ emptyText: <EmptyState description="暂无投诉工单" /> }}
        columns={[
          { title: '投诉人', dataIndex: 'complainant', key: 'who', width: 90 },
          {
            title: '类型',
            dataIndex: 'complaint_type',
            key: 't',
            width: 100,
            render: (v) => <Tag color="blue">{v}</Tag>,
          },
          { title: '内容', dataIndex: 'description', key: 'd', ellipsis: true },
          {
            title: '状态',
            dataIndex: 'status',
            key: 's',
            width: 100,
            render: (v) =>
              v === 'open' ? <Badge status="error" text="待处理" /> : <Badge status="success" text="已办结" />,
          },
          {
            title: '操作',
            key: 'op',
            width: 90,
            render: (_, r) =>
              r.status === 'open' ? (
                <Button
                  size="small"
                  type="primary"
                  ghost
                  onClick={() => {
                    setResolving(r)
                    setResolution('')
                  }}
                >
                  处理
                </Button>
              ) : null,
          },
        ]}
      />
      <Modal
        title={`处理工单 · ${resolving?.complaint_type || ''}`}
        open={!!resolving}
        onCancel={() => setResolving(null)}
        onOk={submitResolve}
        okText="办结"
        cancelText="取消"
        confirmLoading={submitting}
        okButtonProps={{ disabled: !resolution.trim() }}
      >
        {resolving && (
          <Descriptions column={1} size="small" style={{ marginBottom: 12 }}>
            <Descriptions.Item label="投诉人">{resolving.complainant}</Descriptions.Item>
            <Descriptions.Item label="内容">{resolving.description}</Descriptions.Item>
          </Descriptions>
        )}
        <Input.TextArea
          rows={3}
          maxLength={500}
          showCount
          value={resolution}
          onChange={(e) => setResolution(e.target.value)}
          placeholder="处理意见（办结后对投诉人可见）"
        />
      </Modal>
    </>
  )
}

export default function MarketOps() {
  const [markets, setMarkets] = useState([])
  useEffect(() => {
    api
      .get('/market-ops/markets')
      .then((res) => setMarkets(res?.data ?? res ?? []))
      .catch(() => setMarkets([]))
  }, [])

  const main = markets[0]

  return (
    <>
      <PageHeader title="市场监管" subtitle="巡检记录与投诉工单闭环（市场管理办公室视角）" />
      {main && (
        <Card style={{ marginBottom: 16 }}>
          <Descriptions column={{ xs: 1, sm: 3 }} size="small">
            <Descriptions.Item label="示范市场">
              <strong>{main.name}</strong>
            </Descriptions.Item>
            <Descriptions.Item label="地址">{main.address}</Descriptions.Item>
            <Descriptions.Item label="入驻摊位">
              <Tag color="green">{main.stall_count} 个</Tag>
            </Descriptions.Item>
          </Descriptions>
        </Card>
      )}
      <Card>
        <Tabs
          defaultActiveKey="inspections"
          items={[
            {
              key: 'inspections',
              label: (
                <span>
                  <FileProtectOutlined /> 巡检记录
                </span>
              ),
              children: <InspectionsTable />,
            },
            {
              key: 'complaints',
              label: (
                <span>
                  <SafetyCertificateOutlined /> 投诉工单
                </span>
              ),
              children: <ComplaintsTable />,
            },
          ]}
        />
      </Card>
    </>
  )
}
