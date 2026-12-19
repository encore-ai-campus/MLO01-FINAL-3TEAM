# frozen_string_literal: true
require "time"
require_relative "notify"

module ProductionNotice
  extend self
  D = DiscordNotice
  REPO = "encore-ai-campus/MLO01-FINAL-3TEAM"
  IMAGE = "ghcr.io/#{REPO.downcase}/vip-web@"
  APP = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/vip-web"
  DEPLOY = "/apis/apps/v1/namespaces/voc-live/deployments/"
  STATE = "/api/v1/namespaces/voc-live/configmaps/vip-discord-receipt"
  ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"

  def kube(path, patch = nil)
    uri = URI("https://kubernetes.default.svc" + path)
    req = (patch ? Net::HTTP::Patch : Net::HTTP::Get).new(path)
    req["Authorization"] = "Bearer " + File.read("#{ACCOUNT}/token").strip
    if patch
      req["Content-Type"] = "application/merge-patch+json"
      req.body = JSON.generate(patch)
    end
    res = Net::HTTP.start(uri.host, uri.port, nil, nil, nil, nil, use_ssl: true,
                          ca_file: "#{ACCOUNT}/ca.crt", open_timeout: 3, read_timeout: 4) { |c| c.request(req) }
    raise D::Error, "배포 상태 조회 또는 기록 실패" unless res.code == "200"
    JSON.parse(res.body)
  end

  def ready_count(dep, name, image)
    spec, status = dep.values_at("spec", "status")
    return unless status && !dep.dig("metadata", "deletionTimestamp")
    return unless status["observedGeneration"] == dep.dig("metadata", "generation")
    n = spec.fetch("replicas")
    return unless n.positive? && %w[replicas updatedReplicas readyReplicas availableReplicas].all? { |k| status[k] == n }
    return unless spec.dig("template", "spec", "containers").any? { |c| c["name"] == name && c["image"] == image }
    "#{n}/#{n} 정상"
  end

  def revision(app)
    s = app.fetch("status")
    op = s["operationState"]
    return unless s.dig("sync","status") == "Synced" && s.dig("health","status") == "Healthy"
    return unless op && op["phase"] == "Succeeded" && op["finishedAt"]
    rev = s.dig("sync","revision")
    return unless rev && rev == op.dig("syncResult","revision")
    D.sha(rev)
  end

  def payload(app, web, worker)
    rev = revision(app)
    return unless rev
    a, b = [web, worker].map { |obj| obj.dig("metadata","annotations") || {} }
    return unless %w[commit amd64 run attempt ci pr].all? { |k| a["delivery.vip/"+k] == b["delivery.vip/"+k] }
    digest = a["delivery.vip/amd64"]
    return unless digest.to_s.match?(/\Asha256:[0-9a-f]{64}\z/)
    w = ready_count(web, "web", IMAGE + digest)
    s = ready_count(worker, "worker", IMAGE + digest)
    return unless w && s
    sha = D.sha(a["delivery.vip/commit"])
    run = D.number(a["delivery.vip/run"])
    attempt = D.number(a["delivery.vip/attempt"])
    pr = a["delivery.vip/pr"]
    op = app.dig("status","operationState")
    # A successful Argo sync can precede the worker's readiness probe.
    finishes = [op.fetch("finishedAt")]
    [web,worker].each do |dep|
      condition = Array(dep.dig("status","conditions")).find do |c|
        c["type"] == "Progressing" && c["reason"] == "NewReplicaSetAvailable"
      end
      finishes << condition.fetch("lastUpdateTime") if condition
    end
    finish = finishes.map { |t| Time.iso8601(t) }.max
    elapsed = (finish - Time.iso8601(op.fetch("startedAt"))).round
    return if elapsed.negative?
    D.card("production", REPO, "#{D.github(REPO)}/actions/runs/#{run}/attempts/#{attempt}", {
      "web"=>w, "worker"=>s, "pr"=>pr ? "##{D.number(pr)}" : "기록 없음", "commit"=>sha[0,12],
      "completed"=>finish.getlocal("+09:00").strftime("%m/%d %H:%M:%S"),
      "elapsed"=>"#{elapsed / 60}분 #{elapsed % 60}초", "digest"=>digest[7,12], "gitops"=>rev[0,12],
      "health"=>"Synced · Healthy", "run"=>"##{run} · #{attempt}회차"
    })
  end

  def check
    app = kube(APP)
    rev = revision(app)
    return unless rev
    state = kube(STATE)
    last = state.dig("data","revision")
    return if last == rev
    card = payload(app, kube(DEPLOY+"web"), kube(DEPLOY+"vip-aws-softening"))
    return unless card && revision(kube(APP)) == rev
    # First installation records a baseline without announcing an old rollout.
    D.deliver(ENV.fetch("DISCORD_CICD_WEBHOOK_URL").strip, card) if last
    kube(STATE, {"metadata"=>{"resourceVersion"=>state.fetch("metadata").fetch("resourceVersion")},
                 "data"=>{"revision"=>rev}})
  end
end

if $PROGRAM_NAME == __FILE__
  loop do
    begin
      ProductionNotice.check
    rescue StandardError => error
      warn "운영 배포 확인 또는 Discord 전송 실패 (#{error.class})"
    end
    sleep 30
  end
end
