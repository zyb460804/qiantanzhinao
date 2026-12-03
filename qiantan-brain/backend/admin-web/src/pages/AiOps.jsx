import { useState, useEffect, useCallback } from 'react'
import { Card, Table, Tag, Select, Space, Row, Col, Statistic, Button } from 'antd'
import {
  ReloadOutlined,
  BulbOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  MessageOutlined,
} from '@ant-design/icons'
import EmptyState, { ErrorState } from '../components/EmptyState'
import PageHeader from '../components/PageHeader'
import api from '../api/client'

const actionTypes = {
  restock_suggest: { label: '补货建议', color: 'blue', icon: <BulbOutlined /> },
  price_adjust: { label: '调价建议', color: 'orange', icon: <BulbOutlined /> },
  waste_alert: { label: '损耗预警', color: 'red', icon: <BulbOutlined /> },
  promotion: { label: '促销建议', color: 'purple', icon: <BulbOutlined /> },
  auto_reorder: { label: '自动补货', color: 'green', icon: <CheckCircleOutlined /> },
  daily_report: { label: '日报推送', color: 'cyan', icon: <CheckCircleOutlined /> },
}

export default function AiOps() {
  const [data, setData] = useState({ items: [], total: 0 })
  const [stats, setStats] = useState(null)
  const [filterType, setFilterType] = useState(undefined)
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  // 错误态与空态分离：接口挂掉时如实显示「加载失败 + 重试」，
  // 不再用「暂无数据」空态冒充（运营会误判平台无动作记录）
  const [error, setError] = useState(null)

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const params = { page, page_size: pageSize }
      if (filterType) params.action_type = filterType
      const [actionsRes, statsRes] = await Promise.all([
        api.get('/aiops/actions', { params }),
        api.get('/aiops/stats').catch(() => null),
      ])
      setData(actionsRes)
      setStats(statsRes)
    } catch (err) {
      setError(err?.response?.data?.detail || err?.message || '加载数据失败')
    } finally {
      setLoading(false)
    }
  }, [page, pageSize, filterType])

  useEffect(() => {
    fetchData()
  }, [fetchData])

  const columns = [
    { title: '租户', dataIndex: 'tenant_name', key: 'tenant_name', width: 120 },
    {
      title: '类型',
      dataIndex: 'action_type',
      key: 'action_type',
      width: 100,
      render: (v) => {
        const t = actionTypes[v] || { label: v, color: 'default' }
        return (
          <Tag color={t.color} icon={t.icon}>
            {t.label}
          </Tag>
        )
      },
    },
    { title: '内容', dataIndex: 'title', key: 'title', width: 240 },
    { title: '详情', dataIndex: 'detail', key: 'detail', ellipsis: true },
    {
      title: '执行状态',
      key: 'executed',
      width: 100,
      render: (_, r) =>
        r.executed ? (
          <Tag color="green" icon={<CheckCircleOutlined />}>
            已执行
          </Tag>
        ) : (
          <Tag color="default" icon={<ClockCircleOutlined />}>
            待处理
          </Tag>
        ),
    },
    {
      title: '结果',
      dataIndex: 'result',
      key: 'result',
      width: 80,
      render: (v) =>
        v === 'success' ? (
          <Tag color="green">成功</Tag>
        ) : v === 'failed' ? (
          <Tag color="red">失败</Tag>
        ) : (
          <Tag>待定</Tag>
        ),
    },
    { title: '时间', dataIndex: 'created_at', key: 'created_at', width: 150 },
  ]

  if (error) {
    return (
      <div>
        <PageHeader title="AI 运营中心" subtitle="AI 自动生成的经营建议与自动执行的动作记录" />
        <ErrorState message={error} onRetry={fetchData} />
      </div>
    )
  }

  return (
    <div>
      <PageHeader title="AI 运营中心" subtitle="AI 自动生成的经营建议与自动执行的动作记录" />

      <Row gutter={16} style={{ marginBottom: 24 }}>
        <Col xs={12} sm={12} lg={6}>
          <Card style={{ borderRadius: 10 }}>
            <Statistic
              title="AI 问数（今日）"
              value={stats?.ai_ask?.today ?? 0}
              prefix={<MessageOutlined style={{ color: '#00A06A' }} />}
              suffix={
                <span style={{ fontSize: 13, color: '#8c8c8c' }}>
                  {' '}
                  累计 {stats?.ai_ask?.total ?? 0} · {stats?.ai_ask?.active_tenants ?? 0} 摊位在用
                </span>
              }
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card>
            <Statistic
              title="AI 动作总数"
              value={stats?.total_actions ?? data.total ?? 0}
              prefix={<BulbOutlined style={{ color: '#00A06A' }} />}
            />
          </Card>
        </Col>
        <Col xs={12} sm={12} lg={6}>
          <Card style={{ borderRadius: 10 }}>
            <Statistic
              title="已自动执行"
              value={stats?.executed ?? 0}
              prefix={<CheckCircleOutlined style={{ color: '#00B578' }} />}
            />
          </Card>
        </Col>
        <Col xs={12} sm={12} lg={6}>
          <Card style={{ borderRadius: 10 }}>
            <Statistic
              title="执行率"
              value={stats?.adoption_rate || '0%'}
              prefix={<CheckCircleOutlined style={{ color: '#3478F6' }} />}
            />
          </Card>
        </Col>
      </Row>

      <Card style={{ borderRadius: 10 }}>
        <Space style={{ marginBottom: 16 }} wrap>
          <Select
            allowClear
            placeholder="动作类型"
            style={{ width: 140 }}
            value={filterType}
            onChange={(value) => {
              setFilterType(value)
              setPage(1)
            }}
            options={Object.entries(actionTypes).map(([v, t]) => ({ value: v, label: t.label }))}
          />
          <Button icon={<ReloadOutlined />} onClick={fetchData}>
            刷新
          </Button>
        </Space>
        {data.items.length === 0 && !loading ? (
          <EmptyState description="暂无 AI 运营记录" />
        ) : (
          <Table
            dataSource={data.items}
            columns={columns}
            rowKey="id"
            size="middle"
            loading={loading}
            pagination={{
              current: page,
              pageSize,
              total: data.total || 0,
              showSizeChanger: true,
              showQuickJumper: true,
              showTotal: (t) => `共 ${t} 条`,
              onChange: (nextPage, nextPageSize) => {
                setPage(nextPage)
                setPageSize(nextPageSize)
              },
            }}
            scroll={{ x: 900 }}
          />
        )}
      </Card>
    </div>
  )
}
