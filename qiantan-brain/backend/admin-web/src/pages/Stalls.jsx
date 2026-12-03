import { useCallback, useEffect, useState } from 'react'
import { Card, Col, Row, Statistic, Table, Tag } from 'antd'
import { ShopOutlined, MessageOutlined, AppstoreOutlined } from '@ant-design/icons'
import PageHeader from '../components/PageHeader'
import EmptyState, { ErrorState } from '../components/EmptyState'
import api from '../api/client'

const planTone = (name) => {
  if (!name) return 'default'
  if (name.includes('AI')) return 'green'
  if (name.includes('免费')) return 'blue'
  return 'purple'
}

export default function Stalls() {
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  // 错误态与空态分离：接口挂掉时如实显示「加载失败 + 重试」，不用「暂无摊位数据」
  // 冒充（市场方会误判平台无在管摊位）
  const [error, setError] = useState(null)

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.get('/stalls')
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

  const aiActive = items.filter((i) => i.ai_ask_today > 0).length
  const paid = items.filter((i) => i.plan_name && !i.plan_name.includes('免费')).length

  const columns = [
    { title: '摊位/商户', dataIndex: 'name', key: 'name', render: (v) => <strong>{v}</strong> },
    { title: '所属租户', dataIndex: 'tenant_name', key: 'tenant', render: (v) => v || '—' },
    {
      title: '订阅套餐',
      dataIndex: 'plan_name',
      key: 'plan',
      render: (v) => (v ? <Tag color={planTone(v)}>{v}</Tag> : <Tag>未订阅</Tag>),
    },
    {
      title: 'AI 问数（今日）',
      dataIndex: 'ai_ask_today',
      key: 'ai',
      sorter: (a, b) => a.ai_ask_today - b.ai_ask_today,
      render: (v) => (v > 0 ? <Tag color="green">{v} 次</Tag> : <Tag>—</Tag>),
    },
    {
      title: '状态',
      dataIndex: 'subscription_status',
      key: 'status',
      render: (v) =>
        v === 'active' ? (
          <Tag color="green">生效中</Tag>
        ) : v === 'trialing' ? (
          <Tag color="orange">试用</Tag>
        ) : v ? (
          <Tag>{v}</Tag>
        ) : (
          <Tag>—</Tag>
        ),
    },
  ]

  if (error) {
    return (
      <>
        <PageHeader title="摊位管理" subtitle="按摊位维度管理商户、订阅与 AI 使用（市场方视角）" />
        <ErrorState message={error} onRetry={fetchData} />
      </>
    )
  }

  return (
    <>
      <PageHeader title="摊位管理" subtitle="按摊位维度管理商户、订阅与 AI 使用（市场方视角）" />
      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic title="在管摊位" value={items.length} prefix={<ShopOutlined style={{ color: '#00A06A' }} />} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="今日 AI 在用"
              value={aiActive}
              suffix="个摊位"
              prefix={<MessageOutlined style={{ color: '#3478F6' }} />}
            />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card>
            <Statistic
              title="付费订阅"
              value={paid}
              suffix={`/${items.length || 0}`}
              prefix={<AppstoreOutlined style={{ color: '#8B5CF6' }} />}
            />
          </Card>
        </Col>
      </Row>

      <Card>
        <Table
          rowKey="id"
          loading={loading}
          dataSource={items}
          columns={columns}
          pagination={{ pageSize: 10, showSizeChanger: false }}
          locale={{ emptyText: <EmptyState description="暂无摊位数据，商户注册后自动出现" /> }}
          size="middle"
        />
      </Card>
    </>
  )
}
