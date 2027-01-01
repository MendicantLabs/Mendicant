import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { Layout } from '@/components/Layout'
import { RetestProvider } from '@/components/RetestProvider'
import { AssessmentProvider } from '@/components/AssessmentContext'
import { MendicantEventsProvider } from '@/hooks/useMendicantEvents'
import { LoginPage, SetupPage } from '@/pages/AuthPages'
import { DashboardPage } from '@/pages/DashboardPage'
import { TasksPage, NewTaskPage } from '@/pages/TasksPage'
import { TaskDetailPage } from '@/pages/TaskDetailPage'
import { FindingsPage } from '@/pages/FindingsPage'
import { TrafficPage } from '@/pages/TrafficPage'
import { LlmRecordingsPage, ToolExecutionsPage } from '@/pages/TelemetryPages'
import { AssetsPage } from '@/pages/AssetsPage'
import { WorkspacePage } from '@/pages/WorkspacePage'
import { ApprovalsPage } from '@/pages/ApprovalsPage'
import { LlmSettingsPage } from '@/pages/settings/LlmSettingsPage'
import { AgentSettingsPage } from '@/pages/settings/AgentSettingsPage'
import { McpSettingsPage } from '@/pages/settings/McpSettingsPage'
import { SkillsSettingsPage } from '@/pages/settings/SkillsSettingsPage'
import { ToolsSettingsPage } from '@/pages/settings/ToolsSettingsPage'
import { SystemSettingsPage } from '@/pages/settings/SystemSettingsPage'
import { LogsPage } from '@/pages/settings/LogsPage'
import { ReportBuilder } from '@/components/ReportBuilder'
import { PageHeader } from '@/components/ui/common'

function ReportsRoute() {
  return (
    <div className="space-y-4">
      <PageHeader title="Reports" subtitle="Deterministic report builder with redaction and six export formats" />
      <ReportBuilder />
    </div>
  )
}

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/setup" element={<SetupPage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route
          element={
            <MendicantEventsProvider>
              <RetestProvider>
                <AssessmentProvider>
                  <Layout />
                </AssessmentProvider>
              </RetestProvider>
            </MendicantEventsProvider>
          }
        >
          <Route path="/" element={<Navigate to="/dashboard" replace />} />
          <Route path="/dashboard" element={<DashboardPage />} />
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/tasks/new" element={<NewTaskPage />} />
          <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
          <Route path="/findings" element={<FindingsPage />} />
          <Route path="/traffic" element={<TrafficPage />} />
          <Route path="/tool-executions" element={<ToolExecutionsPage />} />
          <Route path="/llm-recordings" element={<LlmRecordingsPage />} />
          <Route path="/assets" element={<AssetsPage />} />
          <Route path="/workspace" element={<WorkspacePage />} />
          <Route path="/approvals" element={<ApprovalsPage />} />
          <Route path="/reports" element={<ReportsRoute />} />
          <Route path="/settings/llm" element={<LlmSettingsPage />} />
          <Route path="/settings/agent" element={<AgentSettingsPage />} />
          <Route path="/settings/mcp" element={<McpSettingsPage />} />
          <Route path="/settings/skills" element={<SkillsSettingsPage />} />
          <Route path="/settings/tools" element={<ToolsSettingsPage />} />
          <Route path="/settings/system" element={<SystemSettingsPage />} />
          <Route path="/settings/logs" element={<LogsPage />} />
          <Route path="*" element={<Navigate to="/dashboard" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  )
}
