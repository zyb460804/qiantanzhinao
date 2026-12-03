import { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Card, Col, Progress, Row, Space, Table, Tag, Typography, theme } from 'antd'
import {
  CheckCircleOutlined,
  FileDoneOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  ScanOutlined,
  ShopOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import {
  Bar,
  CartesianGrid,
  Cell,
  ComposedChart,
  Legend,
  Line,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import api from '../api/client'
import PageHeader from '../components/PageHeader'
import { chartPalette } from '../theme/tokens'

const [GREEN] = chartPalette

// 后端无真实数据时返回 null，统一渲染成「—」——不补百分比符号，也不猜数值
const fmtRate = (value) => (value == null ? '—' : `${value}%`)

export default function FoodSafety() {
  const { token } = theme.useToken()
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  // 诚实口径：API 失败时展示错误态与重试入口，绝不回退到虚构演示数据
  // （监管语境下假合格率/假预警比空白更危险）
  const [error, setError] = useState(null)

  const fetchData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.get('/food-safety/market-overview')
      setData(res?.data || res)
    } catch (e) {
      setData(null)
      setError(e?.response?.data?.detail || e?.message || '网络异常，请稍后重试')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    fetchData()
  }, [fetchData])

  const summary = data?.summary || {}

  const categoryColumns = [
    { title: '农产品品类', dataIndex: 'category', key: 'category', render: (t) => <strong>{t}</strong> },
    { title: '抽检批次数', dataIndex: 'inspected', key: 'inspected', render: (v) => `${v} 批次` },
    {
      title: '快检合格率',
      dataIndex: 'pass_rate',
      key: 'pass_rate',
      render: (v) =>
        v == null ? (
          <span>—</span>
        ) : (
          <Space direction="horizontal" size="small">
            <Progress percent={v} size="small" strokeColor={v >= 99 ? '#10b981' : '#f59e0b'} style={{ width: 120 }} />
            <span>{v}%</span>
          </Space>
        ),
    },
    {
      title: '平均酶抑制率',
      dataIndex: 'avg_inhibition',
      key: 'avg_inhibition',
      render: (v) => (v == null ? '—' : `${v}% (国标≤50%)`),
    },
    {
      title: '安全评级',
      dataIndex: 'risk_level',
      key: 'risk_level',
      render: (t) => <Tag color={t === '极优' ? 'success' : 'processing'}>{t}</Tag>,
    },
  ]

  const alertColumns = [
    { title: '预警编号', dataIndex: 'id', key: 'id' },
    { title: '所属摊位', dataIndex: 'stall', key: 'stall', render: (t) => <strong>{t}</strong> },
    { title: '抽检商品', dataIndex: 'product', key: 'product' },
    {
      title: '抑制率超标值',
      dataIndex: 'inhibition',
      key: 'inhibition',
      render: (v) => <span style={{ color: '#ef4444', fontWeight: 'bold' }}>{v}</span>,
    },
    {
      title: '闭环处置状态',
      dataIndex: 'status',
      key: 'status',
      render: (t, r) => <Tag color={r.level === 'danger' ? 'error' : 'warning'}>{t}</Tag>,
    },
    { title: '处置时间', dataIndex: 'action_time', key: 'action_time' },
  ]

  return (
    <div className="food-safety-dashboard" style={{ paddingBottom: 40 }}>
      <PageHeader
        title="农贸市场管理办公室 · 食品安全与农残快检监管大屏"
        subtitle="国家食品安全示范城市支撑中枢 · 100% 晨检覆盖 · 一物一码阳光追溯"
        extra={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={fetchData} loading={loading}>
              刷新数据
            </Button>
          </Space>
        }
      />

      {/* 错误态：不回退虚构演示数据，如实展示失败原因与重试入口 */}
      {error ? (
        <Alert
          message="食安大屏数据加载失败"
          description={`${error}。监管口径以真实批次数据为准，本页不展示演示数据，请检查网络后重试。`}
          type="error"
          showIcon
          style={{ marginBottom: 20 }}
          action={
            <Button size="small" danger onClick={fetchData}>
              重试
            </Button>
          }
        />
      ) : null}

      {/* 顶部指挥中心 KPI 卡片（字段缺失时显示 —，不用假数兜底） */}
      {data ? (
        <Row gutter={[16, 16]} style={{ marginBottom: 20 }}>
          <Col xs={24} sm={12} md={6}>
            <Card variant="borderless" className="fs-kpi-card fs-kpi-card--green">
              <Typography.Text type="secondary">农残快检总体合格率</Typography.Text>
              <div className="fs-kpi-card__value">{fmtRate(summary.overall_pass_rate)}</div>
              <Typography.Text className="fs-kpi-card__sub">
                <CheckCircleOutlined /> 基于近 14 日真实批次快检统计
              </Typography.Text>
            </Card>
          </Col>

          <Col xs={24} sm={12} md={6}>
            <Card variant="borderless" className="fs-kpi-card fs-kpi-card--blue">
              <Typography.Text type="secondary">全市场抽检覆盖批次</Typography.Text>
              <div className="fs-kpi-card__value">{summary.total_inspections ?? '—'}</div>
              <Typography.Text className="fs-kpi-card__sub">
                <ShopOutlined /> 覆盖 {summary.active_stalls_covered ?? '—'} 个在营摊位
              </Typography.Text>
            </Card>
          </Col>

          <Col xs={24} sm={12} md={6}>
            <Card variant="borderless" className="fs-kpi-card fs-kpi-card--yellow">
              <Typography.Text type="secondary">酶抑制率极优占比 (&lt;15%)</Typography.Text>
              <div className="fs-kpi-card__value">{fmtRate(summary.excellent_inhibition_rate)}</div>
              <Typography.Text className="fs-kpi-card__sub">
                <SafetyCertificateOutlined /> 国标临界线 50%
              </Typography.Text>
            </Card>
          </Col>

          <Col xs={24} sm={12} md={6}>
            <Card variant="borderless" className="fs-kpi-card fs-kpi-card--pink">
              <Typography.Text type="secondary">不合格批次闭环处置率</Typography.Text>
              <div className="fs-kpi-card__value">{fmtRate(summary.closed_loop_disposal_rate)}</div>
              <Typography.Text className="fs-kpi-card__sub">
                <FileDoneOutlined /> 不合格批次联动摊主端锁定停售
              </Typography.Text>
            </Card>
          </Col>
        </Row>
      ) : null}

      {/* 核心态势走势图表 */}
      {data ? (
        <Row gutter={[16, 16]} style={{ marginBottom: 20 }}>
          <Col xs={24} lg={16}>
            <Card
              title={
                <Space>
                  <SafetyCertificateOutlined style={{ color: '#10b981' }} />
                  <span>全市场近 14 日农残快检合格率走势与每日抽检量 (Trend Map)</span>
                </Space>
              }
              variant="borderless"
            >
              <div style={{ height: 320, width: '100%' }}>
                <ResponsiveContainer width="100%" height="100%">
                  <ComposedChart data={data?.trend_14d || []}>
                    <CartesianGrid strokeDasharray="3 3" stroke={token.colorBorderSecondary} />
                    <XAxis dataKey="date" stroke="#64748b" />
                    <YAxis yAxisId="left" domain={[96, 100]} stroke="#10b981" unit="%" />
                    <YAxis yAxisId="right" orientation="right" stroke="#60a5fa" />
                    <Tooltip />
                    <Legend />
                    <Bar
                      yAxisId="right"
                      dataKey="inspected_count"
                      name="每日抽检批次"
                      fill="#bfdbfe"
                      barSize={20}
                      radius={[4, 4, 0, 0]}
                    />
                    <Line
                      yAxisId="left"
                      type="monotone"
                      dataKey="pass_rate"
                      name="合格率 (%)"
                      stroke="#10b981"
                      strokeWidth={3}
                      dot={{ r: 4 }}
                    />
                  </ComposedChart>
                </ResponsiveContainer>
              </div>
            </Card>
          </Col>

          <Col xs={24} lg={8}>
            <Card
              title={
                <Space>
                  <ScanOutlined style={{ color: '#3b82f6' }} />
                  <span>农产品产地直采溯源源头分布</span>
                </Space>
              }
              variant="borderless"
            >
              <div style={{ height: 260, width: '100%' }}>
                <ResponsiveContainer width="100%" height="100%">
                  <PieChart>
                    <Pie
                      data={data?.origin_distribution || []}
                      cx="50%"
                      cy="50%"
                      innerRadius={55}
                      outerRadius={85}
                      paddingAngle={4}
                      dataKey="value"
                    >
                      {(data?.origin_distribution || []).map((entry, index) => (
                        <Cell key={`cell-${index}`} fill={entry.color || GREEN} />
                      ))}
                    </Pie>
                    <Tooltip formatter={(value) => `${value}%`} />
                  </PieChart>
                </ResponsiveContainer>
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'center' }}>
                {(data?.origin_distribution || []).map((it) => (
                  <Tag key={it.name} color={it.color}>
                    {it.name}: {it.value}%
                  </Tag>
                ))}
              </div>
            </Card>
          </Col>
        </Row>
      ) : null}

      {/* 品类快检明细与异常处置联动表 */}
      {data ? (
        <Row gutter={[16, 16]}>
          <Col xs={24} lg={14}>
            <Card title="各生鲜品类农残抑制率检测矩阵" variant="borderless">
              <Table
                dataSource={data?.category_breakdown || []}
                columns={categoryColumns}
                rowKey="category"
                pagination={false}
                size="middle"
              />
            </Card>
          </Col>

          <Col xs={24} lg={10}>
            <Card
              title={
                <Space>
                  <WarningOutlined style={{ color: '#f59e0b' }} />
                  <span>市监闭环处置预警记录</span>
                </Space>
              }
              variant="borderless"
            >
              <Alert
                message="处置口径说明"
                description="快检不合格批次由摊主端执行锁定/召回/销毁，处置全程写审计留痕；预警记录取自真实不合格或已处置批次。"
                type="info"
                showIcon
                style={{ marginBottom: 16 }}
              />
              <Table
                dataSource={data?.recent_alerts || []}
                columns={alertColumns}
                rowKey="id"
                pagination={false}
                size="small"
              />
            </Card>
          </Col>
        </Row>
      ) : null}
    </div>
  )
}
