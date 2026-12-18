set -eu
# Update a single existing web deployment, never create another workload.
stage=${1:?use pdf, registry, sync or auto}
case "$stage" in
pdf)
  kubectl -n voc-live patch deployment web --type=strategic --patch-file pdf.yaml
  kubectl -n voc-live rollout status deploy/web --timeout=300s
  ;;
registry)
  kubectl -n voc-live get secret vip-web-registry -o name
  kubectl -n voc-live patch deployment web --type=strategic --patch-file registry.yaml
  kubectl -n voc-live rollout status deploy/web --timeout=300s
  ;;
sync)
  kubectl -n argocd patch application vip-web --type=merge -p '{"operation":{"initiatedBy":{"username":"bootstrap"},"sync":{"syncOptions":["ServerSideApply=true","Validate=false","ClientSideApplyMigration=false","FailOnSharedResource=true"]}}}'
  ;;
auto)
  kubectl -n argocd wait application/vip-web --for=jsonpath='{.status.operationState.phase}'=Succeeded --timeout=300s
  kubectl -n argocd wait application/vip-web --for=jsonpath='{.status.sync.status}'=Synced --timeout=300s
  kubectl -n argocd wait application/vip-web --for=jsonpath='{.status.health.status}'=Healthy --timeout=300s
  kubectl -n voc-live rollout status deploy/web --timeout=300s
  kubectl -n voc-live exec -i deploy/web -- python - < verify.py
  kubectl -n argocd patch application vip-web --type=merge -p '{"spec":{"syncPolicy":{"automated":{"enabled":true,"prune":false,"selfHeal":false,"allowEmpty":false}}}}'
  ;;
*) exit 2 ;;
esac
