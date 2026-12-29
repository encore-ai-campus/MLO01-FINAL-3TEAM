require "digest"
abort "unexpected upstream manifest" unless Digest::SHA256.file(ARGV.fetch(0)).hexdigest == "4ef58c3726ada9932de025ac6891cf473e2aefacfbf4d70b63a44f287947094f"
require "yaml"
require "json"
docs=YAML.load_stream(File.read(ARGV.fetch(0))).compact
docs.reject!{|d| d["kind"].start_with?("ClusterRole") || d["metadata"]["name"].start_with?("argocd-applicationset-controller")}
docs.each do |d|
  case d["metadata"]["name"]
  when "argocd-cm"
    d["data"]={"resource.respectRBAC"=>"normal","resource.inclusions"=>"- apiGroups: [apps]\n  kinds: [Deployment]\n  clusters: ['*']\n- apiGroups: [batch]\n  kinds: [Job]\n  clusters: ['*']\n","timeout.reconciliation"=>"60s","timeout.reconciliation.jitter"=>"10s","application.resourceTrackingMethod"=>"annotation"}
  end
end
def policy(kind,name,rules,ns=nil)
  m={"name"=>name}
  m["namespace"]=ns if ns
  base={"apiVersion"=>"rbac.authorization.k8s.io/v1"}
  [base.merge("kind"=>kind,"metadata"=>m,"rules"=>rules),base.merge("kind"=>kind+"Binding","metadata"=>m,"subjects"=>[{"kind"=>"ServiceAccount","name"=>"argocd-application-controller","namespace"=>"argocd"}],"roleRef"=>{"apiGroup"=>"rbac.authorization.k8s.io","kind"=>kind,"name"=>name})]
end
docs+=policy("ClusterRole","vip-web-observe",[{"apiGroups"=>["apps"],"resources"=>["deployments"],"verbs"=>%w[get list watch]}])
targets = ["web"]
targets.concat(%w[pdf-worker management-worker]) if ENV["VIP_SPLIT_WORKERS_AUTO_PROMOTE"] == "true"
targets << "vip-aws-softening" if ENV["VIP_SOFTENING_AUTO_PROMOTE"] == "true"
targets << "ticket-embeddings" if ENV["VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE"] == "true"
docs+=policy("Role","vip-web-delivery",[{"apiGroups"=>["apps"],"resources"=>["deployments"],"resourceNames"=>targets,"verbs"=>%w[get patch]}],"voc-live")
docs.each{|d| d["metadata"]["namespace"]||="argocd" unless %w[CustomResourceDefinition ClusterRole ClusterRoleBinding].include?(d["kind"])}
puts JSON.generate({"kind"=>"List","apiVersion"=>"v1","items"=>docs})
