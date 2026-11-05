import { useEffect, useState } from 'react'
import { Card, Col, Progress, Row, Statistic, Table, Tabs, Tag } from 'antd'
import { SendOutlined, CheckCircleOutlined, RiseOutlined } from '@ant-design/icons'
import PageHeader from '../components/PageHeader'
import EmptyState from '../components/EmptyState'
import api from '../api/client'

const statusTone = {
  sent: { color: 'green', label: '已送达' },
  failed: { color: 'red', label: '失败' },
  skipped_no_quota: { color: 'orange', label: '无配额' },
  skipped_disabled: { color: 'default', label: '商户关闭' },
}

function StatsPane() {
  const [stats, setStats] = useState(null)
  useEffect(() => {
    api
      .get('/notifications/stats')
      .then((res) => setStats(res?.data ?? res))
      .catch(() => setStats(null))
  }, [])

  if (!stats) return <EmptyState description="推送统计加载失败" />
  const rate = stats.delivery_rate === '—' ? 0 : parseFloat(stats.delivery_rate) || 0
  const skipped = (stats.by_status.skipped_no_quota || 0) + (stats.by_status.skipped_disabled || 0)

  return (
    <>
      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic title="近 7 日下发" value={stats.total} suffix="条" prefix={<SendOutlined style={{ color: '#00A06A' }} />} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic title="送达率" value={rate} precision={1} suffix="%" prefix={<CheckCircleOutlined style={{ color: '#00B578' }} />} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic title="跳过（配额/关闭）" value={skipped} suffix="条" prefix={<RiseOutlined style={{ color: '#FFA800' }} />} />
          </Card>
        </Col>
      </Row>

      <Row gutter={[16, 16]}>
        <Col xs={24} md={12}>
          <Card title="送达率" size="small">
            <Progress type="dashboard" percent={rate} strokeColor="#00A06A" />
          </Card>
        </Col>
        <Col xs={24} md={12}>
          <Card title="事件分布（近 7 日）" size="small">
            {Object.entries(stats.by_event || {}).map(([k, v]) => (
              <div key={k} style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 0', borderBottom: '1px solid rgba(0,0,0,0.04)' }}>
                <span>{k}</span>
                <Tag color="green">{v}</Tag>
              </div>
            ))}
          </Card>
        </Col>
      </Row>
    </>
  )
}

function LogsPane() {
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)

  const load = (status) =>
    api
      .get('/notifications/logs', status ? { params: { status } } : undefined)
      .then((res) => setItems(res?.data ?? res ?? []))
      .catch(() => setItems([]))
      .finally(() => setLoading(false))

  useEffect(() => {
    load()
  }, [])

  return (
    <Table
      rowKey="id"
      loading={loading}
      dataSource={items}
      size="middle"
      pagination={{ pageSize: 10, showSizeChanger: false }}
      locale={{ emptyText: <EmptyState description="暂无推送流水" /> }}
      columns={[
        { title: '摊位', dataIndex: 'merchant_name', key: 'm', render: (v) => v || '—' },
        { title: '事件', dataIndex: 'event_key', key: 'e', render: (v) => <Tag color="blue">{v}</Tag> },
        {
          title: '状态',
          dataIndex: 'status',
          key: 's',
          filters: Object.entries(statusTone).map(([value, { label }]) => ({ text: label, value })),
          onFilter: (v, r) => r.status === v,
          render: (v) => {
            const t = statusTone[v] || { color: 'default', label: v }
            return <Tag color={t.color}>{t.label}</Tag>
          },
        },
        { title: '说明', dataIndex: 'detail', key: 'd', ellipsis: true },
        { title: '时间', dataIndex: 'created_at', key: 'at', render: (v) => (v ? v.slice(0, 16).replace('T', ' ') : '—') },
      ]}
    />
  )
}

export default function PushMonitor() {
  return (
    <>
      <PageHeader title="推送监控" subtitle="微信订阅消息下发健康度：送达率、事件分布与流水（市场方/运营视角）" />
      <Card>
        <Tabs
          defaultActiveKey="stats"
          items={[
            { key: 'stats', label: '健康度', children: <StatsPane /> },
            { key: 'logs', label: '下发流水', children: <LogsPane /> },
          ]}
        />
      </Card>
    </>
  )
}
