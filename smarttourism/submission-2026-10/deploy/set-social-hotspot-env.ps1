# 智旅灵犀 · 本地 TikHub 抖音热点接口环境变量
# 注意：本文件包含密钥，已被 .gitignore 排除，不要提交或分享。

[Environment]::SetEnvironmentVariable(
  'TIKHUB_API_KEY',
  'h5wpK58O2VjunG2tRKG+5gXqMmeQcohl7wTDskK9TtamsUSaF0Ooahu1Mw==',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'TIKHUB_DOUYIN_BASE_URL',
  'https://api.tikhub.dev',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'TIKHUB_DOUYIN_ENDPOINTS',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'DOUYIN_HOTSPOT_ENDPOINT',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'DOUYIN_ACCESS_TOKEN',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'DOUYIN_CLIENT_TOKEN',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'DOUYIN_CLIENT_KEY',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'XHS_HOTSPOT_ENDPOINT',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'XHS_ACCESS_TOKEN',
  '',
  'User'
)

[Environment]::SetEnvironmentVariable(
  'XHS_APP_ID',
  '',
  'User'
)

Write-Host 'TikHub Douyin hotspot environment variables have been saved. Restart backend service to verify.'
