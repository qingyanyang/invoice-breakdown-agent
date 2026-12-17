using '../main.bicep'

param location = 'australiasoutheast'
param staticWebAppLocation = 'eastasia'
param environment = 'demo'
param prefix = 'eki'

param tags = {
  project: 'enterprise-knowledge-intelligence'
  environment: 'demo'
  managedBy: 'bicep'
}

// Dual-path secrets (empty defaults are for CI file-eval only — do not deploy with empty DATABASE_URL).
// Local: export DATABASE_URL (and optionally LLM_API_KEY), then run infra/scripts/validate-deploy-secrets.sh.
// CI:    infra-cd.yml validates, then --parameters overrides.
// Gates: Phase 1 needs no secrets. When deployContainerApp=true require DATABASE_URL
//        and a non-empty public GHCR containerImage. LLM_API_KEY is optional (skip until LLM is wired).
//
// DATABASE_URL: use Supabase *session pooler* connection string (IPv4-friendly), e.g.
//   postgresql+psycopg://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
// Prefer building/encoding the URL in your secret store; never commit it.
// PostgreSQL schema for the Invoice Breakdown Agent.
param databaseUrl = readEnvironmentVariable('DATABASE_URL', '')
param llmApiKey = readEnvironmentVariable('LLM_API_KEY', '')
param llmBaseUrl = readEnvironmentVariable('LLM_BASE_URL', 'https://api.openai.com/v1')
param classificationModel = readEnvironmentVariable('CLASSIFICATION_MODEL', '')
// The demo Container App has no container runtime and is for internal review only:
// lightweight QA never recalculates, renders or certifies delivery. Other environments default to full.
param qaMode = 'lightweight'
// Non-secure gate: empty(@secure()) is unreliable in ARM, so scripts/CI set this explicitly.
param enableLlmApiKey = false
param operatorTokens = readEnvironmentVariable('OPERATOR_TOKENS', '')
param enableOperatorTokens = !empty(readEnvironmentVariable('OPERATOR_TOKENS', ''))
param postgresSchema = 'invoice_breakdown'
param slackSigningSecret = readEnvironmentVariable('SLACK_SIGNING_SECRET', '')
param slackBotToken = readEnvironmentVariable('SLACK_BOT_TOKEN', '')
param slackTeamId = readEnvironmentVariable('SLACK_TEAM_ID', '')
param slackAppId = readEnvironmentVariable('SLACK_APP_ID', '')
param slackOperatorMap = readEnvironmentVariable('SLACK_OPERATOR_MAP', '{}')
param slackDemoSourceSha256 = readEnvironmentVariable('SLACK_DEMO_SOURCE_SHA256', '')
param enableSlack = false

// Phase 1: false — no Container App until a public GHCR image exists.
// Phase 2: set true + containerImage = 'ghcr.io/qingyanyang/knowledge-intelligence-api:latest'
param deployContainerApp = true
param containerImage = 'ghcr.io/qingyanyang/knowledge-intelligence-api:latest'

param containerCpu = '0.25'
param containerMemory = '0.5Gi'
param minReplicas = 0
param maxReplicas = 2

param corsAllowedOrigins = [
  'http://localhost:5173'
]

param staticWebAppSkuName = 'Free'
