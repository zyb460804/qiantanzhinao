import React from 'react'
import { Card, Form, Input, Button, Typography, message } from 'antd'
import {
  LockOutlined,
  MailOutlined,
  SafetyCertificateOutlined,
  LineChartOutlined,
  RocketOutlined,
} from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../context/AuthContext'

// 左侧品牌叙事卖点（与 docs/market-side-story.md 双轮定位一致，勿虚构能力）
const HIGHLIGHTS = [
  { icon: <LineChartOutlined />, title: '食安监管大屏', desc: '全市场农残快检 · 闭环处置留痕' },
  { icon: <SafetyCertificateOutlined />, title: '租户与摊位管理', desc: '套餐订阅 · 用量计费 · 审计风控' },
  { icon: <RocketOutlined />, title: 'AI 问数运营', desc: '摊主免费开记 · AI 增值订阅' },
]

export default function Login() {
  const navigate = useNavigate()
  const { login } = useAuth()
  const [form] = Form.useForm()
  const [loading, setLoading] = React.useState(false)
  // 同步防重入标记：loading 态要等 React 提交后才会禁用按钮，快速连点或输入框内
  // 回车（form submit 不经过按钮 disabled）仍会触发 onFinish；用 ref 在事件循环内
  // 同步拦截，保证登录请求全程只发一个。
  const submittingRef = React.useRef(false)

  const onFinish = async (values) => {
    if (submittingRef.current) return
    submittingRef.current = true
    setLoading(true)
    try {
      await login(values.email, values.password)
      message.success({ content: '登录成功', key: 'login-success' })
      navigate('/dashboard')
    } catch (err) {
      const detail = err.response?.data?.detail || err.message || '登录失败'
      // 带 key 弹出（与 api/client.js 的 'auth-expired' 同一约定）：
      // 同类错误短时间内只更新同一条 toast，不会叠加多条。
      message.error({ content: typeof detail === 'string' ? detail : '登录失败', key: 'login-error' })
    } finally {
      submittingRef.current = false
      setLoading(false)
    }
  }

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'linear-gradient(135deg, #00754E 0%, #00A06A 45%, #06C77F 100%)',
        position: 'relative',
        overflow: 'hidden',
        padding: 24,
      }}
    >
      {/* 装饰圆 */}
      <div
        style={{
          position: 'absolute',
          width: 620,
          height: 620,
          borderRadius: '50%',
          background: 'rgba(255,255,255,0.06)',
          top: '-220px',
          right: '-120px',
        }}
      />
      <div
        style={{
          position: 'absolute',
          width: 420,
          height: 420,
          borderRadius: '50%',
          background: 'rgba(255,255,255,0.05)',
          bottom: '-160px',
          left: '-110px',
        }}
      />
      <div
        style={{
          position: 'absolute',
          width: 240,
          height: 240,
          borderRadius: '50%',
          background: 'rgba(255,255,255,0.04)',
          top: '38%',
          left: '30%',
        }}
      />

      <div
        style={{
          display: 'flex',
          gap: 0,
          maxWidth: 920,
          width: '100%',
          borderRadius: 20,
          overflow: 'hidden',
          boxShadow: '0 24px 80px rgba(0, 60, 40, 0.35)',
          position: 'relative',
          zIndex: 1,
        }}
      >
        {/* 左：品牌叙事区（宽屏显示） */}
        <div
          style={{
            flex: '1 1 52%',
            background: 'rgba(0, 40, 28, 0.35)',
            backdropFilter: 'blur(14px)',
            color: '#fff',
            padding: '48px 40px',
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'space-between',
            minHeight: 480,
          }}
          className="login-brand-pane"
        >
          <div>
            <div
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                width: 52,
                height: 52,
                borderRadius: 14,
                background: 'rgba(255,255,255,0.16)',
                fontSize: 26,
                marginBottom: 20,
              }}
            >
              🧠
            </div>
            <Typography.Title level={2} style={{ color: '#fff', marginBottom: 8, fontSize: 30 }}>
              千摊智脑
            </Typography.Title>
            <Typography.Text style={{ color: 'rgba(255,255,255,0.82)', fontSize: 15 }}>
              菜市场数字化操作系统 · 市场运营台
            </Typography.Text>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 22 }}>
            {HIGHLIGHTS.map((h) => (
              <div key={h.title} style={{ display: 'flex', gap: 14, alignItems: 'flex-start' }}>
                <div
                  style={{
                    width: 40,
                    height: 40,
                    borderRadius: 12,
                    background: 'rgba(255,255,255,0.14)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    fontSize: 18,
                    flexShrink: 0,
                  }}
                >
                  {h.icon}
                </div>
                <div>
                  <div style={{ fontWeight: 600, fontSize: 15 }}>{h.title}</div>
                  <div style={{ color: 'rgba(255,255,255,0.68)', fontSize: 13, marginTop: 2 }}>{h.desc}</div>
                </div>
              </div>
            ))}
          </div>

          <Typography.Text style={{ color: 'rgba(255,255,255,0.5)', fontSize: 12 }}>
            摊主端小程序 × 市场端运营台 · 双轮驱动
          </Typography.Text>
        </div>

        {/* 右：登录表单 */}
        <Card
          style={{
            flex: '1 1 48%',
            borderRadius: 0,
            border: 'none',
            boxShadow: 'none',
          }}
          styles={{
            body: { padding: '44px 38px', display: 'flex', flexDirection: 'column', justifyContent: 'center' },
          }}
        >
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            欢迎回来
          </Typography.Title>
          <Typography.Text type="secondary" style={{ marginBottom: 28, display: 'block' }}>
            登录市场运营台，管理租户与监管态势
          </Typography.Text>

          <Form name="login" form={form} onFinish={onFinish} autoComplete="off" size="large">
            <Form.Item name="email" validateFirst rules={[{ required: true, message: '请输入账号' }]}>
              <Input prefix={<MailOutlined style={{ color: '#bfbfbf' }} />} placeholder="账号" />
            </Form.Item>

            <Form.Item name="password" rules={[{ required: true, message: '请输入密码' }]}>
              <Input.Password prefix={<LockOutlined style={{ color: '#bfbfbf' }} />} placeholder="密码" />
            </Form.Item>

            <Form.Item style={{ marginBottom: 12 }}>
              <Button
                type="primary"
                htmlType="submit"
                block
                loading={loading}
                style={{
                  height: 44,
                  borderRadius: 10,
                  background: 'linear-gradient(135deg, #00A06A 0%, #06C77F 100%)',
                  border: 'none',
                  fontWeight: 600,
                  fontSize: 16,
                  boxShadow: '0 8px 20px rgba(0, 160, 106, 0.35)',
                }}
              >
                登 录
              </Button>
            </Form.Item>
          </Form>
        </Card>
      </div>
    </div>
  )
}
