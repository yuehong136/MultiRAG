# Go Canvas CodeExec

CodeExec requires an explicitly installed SandboxClient. The default reports
ErrSandboxNotWired. ManagerClient creates a fresh provider instance for each
request, forwards the run context, and attempts bounded cleanup after success,
error or cancellation. Direct local and SSH host execution are unavailable
through ManagerClient for Canvas use.

Self-managed sends the original Python or JavaScript source and arguments to
the existing executor_manager /run protocol. The executor supplies the code
wrapper and owns container isolation and cleanup. The Go client can forward
SANDBOX_EXECUTOR_MANAGER_API_TOKEN to an executor that requires authentication.
The client does not retry execution POSTs.

E2B has a Go SDK implementation. The pinned Aliyun SDK supports control-plane
calls, while the target's unsigned execution URL differs from the data-plane
route used by the Python SDK. Go Aliyun execution returns an explicit error.
Remote vendor acceptance requires the respective live environment.

CodeExec returns stdout, stderr, exit code and structured content. It can carry
artifact metadata and attachment descriptors. The model-facing result excludes
inline base64 artifact bodies. Hosting and authorized download are separate
consumer responsibilities.
