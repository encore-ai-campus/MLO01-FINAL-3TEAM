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
    return {} if !patch && path.start_with?(DEPLOY) && res.code == "404"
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

  def payload(app, web, worker, recovered: false)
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
    D.card(recovered ? "production_recovered" : "production", REPO, "#{D.github(REPO)}/actions/runs/#{run}/attempts/#{attempt}", {
      "web"=>w, "worker"=>s, "pr"=>pr ? "##{D.number(pr)}" : "기록 없음", "commit"=>sha[0,12],
      "completed"=>finish.getlocal("+09:00").strftime("%m/%d %H:%M:%S"),
      "elapsed"=>"#{elapsed / 60}분 #{elapsed % 60}초", "digest"=>digest[7,12], "gitops"=>rev[0,12],
      "health"=>"Synced · Healthy", "run"=>"##{run} · #{attempt}회차"
    })
  end

  # A normal pull and rolling restart can take several minutes. Track unready
  # time separately from the last confirmed release, including across restarts.
  DELAY = 15 * 60

  def target(app)
    status = app.fetch("status")
    op = status["operationState"] || {}
    desired = status.dig("sync", "revision")
    actual = op.dig("syncResult", "revision") || op.dig("operation", "sync", "revision")
    rev = [desired, actual].find { |v| v.to_s.match?(/\A[0-9a-f]{40}\z/) }
    # Comparison or validation can fail before Argo resolves a Git SHA.
    return ["unresolved", op] if !rev && incident(app, op)
    return unless rev
    # A newly observed desired revision can still have the previous operation.
    current = actual == rev || (actual.to_s.empty? && %w[Failed Error Running].include?(op["phase"]))
    [rev, current ? op : {}]
  end

  def incident(app, op)
    status = app.fetch("status")
    case op["phase"]
    when "Failed" then return "동기화 실패 · Argo CD 작업 내역 확인"
    when "Error" then return "동기화 오류 · Argo CD 작업 내역 확인"
    end
    return "Degraded · 웹과 순화 워커의 복제본 상태 확인" if status.dig("health","status") == "Degraded"
    if Array(status["conditions"]).any? { |c| %w[ComparisonError InvalidSpecError SyncError].include?(c["type"]) }
      return "Argo CD 애플리케이션 설정과 동기화 조건 확인"
    end
    nil
  end

  def receipt(state, data)
    kube(STATE, {"metadata"=>{"resourceVersion"=>state.fetch("metadata").fetch("resourceVersion")},
                 "data"=>data})
  end

  def alert(rev, reason, deployments)
    data = {"stage"=>"Argo CD", "gitops"=>rev[0,12],
            "reason"=>reason || "15분 이상 미완료 · 동기화와 Pod 준비 상태 확인"}
    url = if rev == "unresolved"
            data["gitops"] = "리비전 확인 불가"
            "#{D.github(REPO)}/tree/gitops-web-production"
          else
            "#{D.github(REPO)}/commit/#{rev}"
          end
    # Only associate a run when the current sync and both workloads agree.
    if deployments
      a, b = deployments.map { |d| d.dig("metadata","annotations") || {} }
      if %w[commit run attempt pr].all? { |key| a["delivery.vip/"+key] == b["delivery.vip/"+key] }
        run, attempt, sha, pr = a.values_at("delivery.vip/run","delivery.vip/attempt","delivery.vip/commit","delivery.vip/pr")
        if [run, attempt].all? { |v| v.to_s.match?(/\A[1-9]\d{0,19}\z/) } && sha.to_s.match?(/\A[0-9a-f]{40}\z/)
          data["run"] = "##{run} · #{attempt}회차"
          data["commit"] = sha[0,12]
          data["pr"] = "##{pr}" if pr.to_s.match?(/\A[1-9]\d{0,19}\z/)
          url = "#{D.github(REPO)}/actions/runs/#{run}/attempts/#{attempt}"
        end
      end
    end
    D.card(reason ? "production_failure" : "production_delay", REPO, url, data)
  end

  def check(now = Time.now)
    app = kube(APP)
    rev, op = target(app)
    return unless rev
    state = kube(STATE)
    data = state["data"] || {}
    reason = incident(app, op)
    live = revision(app)
    if live && !reason
      return if data["revision"] == rev && !data["alert"] && !data["pending"]
      deployments = [kube(DEPLOY+"web"), kube(DEPLOY+"vip-aws-softening")]
      card = payload(app, *deployments, recovered: !!data["alert"])
      if card
        fresh = kube(APP)
        return unless revision(fresh) == rev && !incident(fresh, fresh.dig("status","operationState"))
        # On first installation record the healthy baseline silently.
        if data["alert"] || (data["revision"] && data["revision"] != rev)
          D.deliver(ENV.fetch("DISCORD_CICD_WEBHOOK_URL").strip, card)
        end
        return receipt(state, {"revision"=>rev,"alert"=>nil,"pending"=>nil,"since"=>nil})
      end
    end

    # A delay can escalate to a failure. Never downgrade an open failure or
    # repeat the same alert on every poll. A new operation can fail again.
    key = "#{rev}/#{op["startedAt"]}"
    since = data["pending"] == key ? data.fetch("since").to_i : now.to_i
    level = reason ? "failure" : "delay"
    mark = "#{key}/#{level}"
    return if [mark, "#{key}/failure"].include?(data["alert"])
    pending = {"pending"=>key, "since"=>since.to_s}
    if !reason && now.to_i - since < DELAY
      return receipt(state, pending) unless data["pending"] == key
      return
    end
    fresh = kube(APP)
    return unless target(fresh) == [rev, op] && incident(fresh, op) == reason && revision(fresh) == live
    D.deliver(ENV.fetch("DISCORD_CICD_WEBHOOK_URL").strip, alert(rev, reason, deployments))
    receipt(state, pending.merge("alert"=>mark))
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
