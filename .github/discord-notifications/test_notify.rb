require "minitest/autorun"
require_relative "notify"

class DiscordNoticeTest < Minitest::Test
  D = DiscordNotice
  REPO = "team/project"
  SHA = "a" * 40
  URL = "https://discord.com/api/webhooks/#{'1' * 18}/#{'X' * 48}"
  RESPONSE = Struct.new(:code, :headers, :body) { def [](key); headers[key]; end }

  def pr(merged = false, source: REPO)
    {"number"=>25, "title"=>"hello @everyone\nhttps://example.org/private", "body"=>"never-send-body",
     "user"=>{"login"=>"author"}, "merged"=>merged, "merged_by"=>{"login"=>"merger"},
     "state"=>merged ? "closed" : "open", "merged_at"=>merged ? "2026-12-09T12:00:00Z" : nil,
     "merge_commit_sha"=>merged ? SHA : nil,
     "head"=>{"ref"=>"feature/topic", "sha"=>SHA, "repo"=>{"full_name"=>source}},
     "base"=>{"ref"=>"develop", "repo"=>{"full_name"=>REPO}}}
  end

  def signal(event = "pull_request", source: REPO)
    e = run_event("completed","success")
    e["workflow_run"].update("name"=>"Discord PR signal", "path"=>D::SIGNAL_WORKFLOW,
      "event"=>event, "head_branch"=>event == "push" ? "develop" : "feature/topic", "pull_requests"=>[],
      "head_repository"=>{"full_name"=>source}, "run_attempt"=>1, "display_title"=>"untrusted-title")
    e
  end

  def run_event(status, conclusion)
    {"action"=>"completed", "repository"=>{"full_name"=>REPO}, "workflow_run"=>{"name"=>"Develop local release",
     "id"=>99, "run_attempt"=>2, "head_sha"=>SHA, "status"=>status, "conclusion"=>conclusion,
     "path"=>".github/workflows/develop-local.yml", "head_repository"=>{"full_name"=>REPO},
     "event"=>"pull_request", "head_branch"=>"feature/test", "pull_requests"=>[{"number"=>25,"base"=>{"ref"=>"develop"}}]}}
  end

  def test_pr_selection_and_minimum_fields
    [REPO,"other/fork"].each do |source|
      opened = D.event("workflow_run", signal(source: source), REPO, pulls: ->(repo,sha) {
        assert_equal [REPO,SHA], [repo,sha]
        [pr(source: source)]
      })
      assert_equal({"parse"=>[]}, opened["allowed_mentions"])
      embed = opened["embeds"][0]
      assert_equal "PR 생성", embed["title"]
      assert_equal "https://github.com/team/project/pull/25", embed["url"]
      refute_match(/never-send-body|@everyone|example\.org|untrusted-title/, JSON.generate(opened))
    end
  end

  def test_develop_push_rechecks_merger_by_pr_number
    list = ->(*) { [pr(true).merge("merged_by"=>nil)] }
    D.stub(:read_api, ->(path) {
      assert_equal "/repos/team/project/pulls/25", path
      pr(true)
    }) do
      embed = D.event("workflow_run",signal("push"),REPO,pulls: list)["embeds"].first
      assert_equal "PR 병합", embed["title"]
      assert_includes embed["fields"].map { |f| f[:value] }, "merger"
    end
    [{"merged"=>false},{"number"=>26},{"merge_commit_sha"=>"b"*40}].each do |changed|
      D.stub(:read_api, pr(true).merge(changed)) do
        assert_nil D.event("workflow_run",signal("push"),REPO,pulls: list)
      end
    end
  end

  def test_wrong_branch_ambiguous_and_unmerged_commits_never_announce
    [["pull_request","head","sha","b"*40],["pull_request","head","ref","other"],
     ["pull_request","head","repo",{"full_name"=>"other/fork"}],["pull_request","base","ref","main"],
     ["push","base","ref","main"],["push","base","repo",{"full_name"=>"other/fork"}]].each do |event,key,field,value|
      row = pr(event == "push")
      row[key][field] = value
      assert_nil D.event("workflow_run",signal(event),REPO,pulls: ->(*) { [row] })
    end
    [[],[pr, pr.merge("number"=>26)],[pr(true)]].each do |rows|
      assert_nil D.event("workflow_run",signal,REPO,pulls: ->(*) { rows })
    end
    [[],[pr],[pr(true).merge("merged_at"=>nil)],[pr(true).merge("merge_commit_sha"=>"b"*40)]].each do |rows|
      assert_nil D.event("workflow_run",signal("push"),REPO,pulls: ->(*) { rows })
    end
  end

  def test_untrusted_run_and_repeat_attempts_are_ignored
    [{"name"=>"spoof"},{"path"=>"elsewhere.yml"},{"event"=>"workflow_dispatch"},{"run_attempt"=>2},
     {"status"=>"in_progress"},{"conclusion"=>"failure"},{"event"=>"push","head_branch"=>"main"}].each do |changes|
      e = signal
      e["workflow_run"].update(changes)
      assert_nil D.event("workflow_run",e,REPO,pulls: ->(*) { flunk })
    end
    assert_nil D.event("workflow_run",signal("push", source: "other/fork"),REPO,pulls: ->(*) { flunk })
    assert_nil D.event("workflow_run",signal,"other/repo",pulls: ->(*) { flunk })
    assert_nil D.event("pull_request_target",signal,REPO,pulls: ->(*) { flunk })
  end

  def test_develop_push_and_feature_pr_only
    e = run_event("completed","failure")
    run = e["workflow_run"]
    assert_includes D.event("workflow_run",e,REPO)["embeds"][0]["fields"].map { |f| f[:value] }, "feature/test → develop"
    run["pull_requests"][0]["base"]["ref"] = "main"
    assert_nil D.event("workflow_run",e,REPO,pulls: ->(*) { flunk })
    run.update("event"=>"push","head_branch"=>"develop","pull_requests"=>[])
    assert D.event("workflow_run",e,REPO,pulls: ->(*) { flunk })
    %w[main feature/test].each do |branch|
      run["head_branch"] = branch
      assert_nil D.event("workflow_run", e, REPO)
    end
    run["head_branch"] = "develop"
    run["head_repository"]["full_name"] = "other/fork"
    assert_nil D.event("workflow_run",e,REPO)
    run["head_repository"]["full_name"] = REPO
    run["path"] = ".github/workflows/model-canary.yml"
    assert_nil D.event("workflow_run",e,REPO)
    run["path"] = D::RELEASE_WORKFLOW
    run["event"] = "workflow_dispatch"
    assert_nil D.event("workflow_run",e,REPO)
  end

  def test_missing_pr_metadata_is_resolved_by_commit_source_repo_and_branch
    e = run_event("completed","failure")
    run = e["workflow_run"]
    run.update("pull_requests"=>[], "head_repository"=>{"full_name"=>"contributor/fork"})
    target = {"number"=>25, "base"=>{"ref"=>"develop","repo"=>{"full_name"=>REPO}},
              "head"=>{"ref"=>"feature/test","repo"=>{"full_name"=>"contributor/fork"}}}
    other_source = target.merge("number"=>26, "head"=>{"ref"=>"another","repo"=>{"full_name"=>"contributor/fork"}})
    other_fork = target.merge("number"=>27, "head"=>{"ref"=>"feature/test","repo"=>{"full_name"=>"other/fork"}})
    negative = target.merge("base"=>{"ref"=>"main","repo"=>{"full_name"=>REPO}})
    card = D.event("workflow_run",e,REPO,pulls: ->(repo,sha) {
      assert_equal [REPO,SHA], [repo,sha]
      [other_source,other_fork,target]
    })
    assert_equal "#25", card["embeds"][0]["fields"].find { |f| f[:name]=="PR" }[:value]
    [[],[negative],[negative,target],[other_fork,other_source]].each do |results|
      assert_nil D.event("workflow_run",e,REPO,pulls: ->(*) { results })
    end
    assert_raises(D::Error) { D.event("workflow_run",e,REPO,pulls: ->(*) { raise D::Error }) }
  end

  def test_commit_lookup_reads_the_next_page
    paths = []
    D.stub(:read_api, ->(path) { paths << path; paths.size == 1 ? Array.new(100, {}) : [{"number"=>3}] }) do
      assert_equal 101, D.commit_pulls(REPO,SHA).size
    end
    assert_equal [1,2].map { |p| "/repos/#{REPO}/commits/#{SHA}/pulls?per_page=100&page=#{p}" }, paths
  end

  def test_ci_only_final_and_same_attempt
    assert_nil D.event("workflow_run", run_event("in_progress", nil), REPO)
    assert_nil D.event("workflow_run", run_event("completed","success"), REPO)
    D::RESULTS.each do |result, label|
      next if result == "success"
      observed = []
      data = D.event("workflow_run", run_event("completed",result), REPO,
                     ->(*args) { observed << args; "silver" })["embeds"].first
      assert_equal "CI · #{label}", data["title"]
      assert_equal "https://github.com/team/project/actions/runs/99/attempts/2", data["url"]
      assert_equal(D::ERRORS.include?(result) ? [[REPO,"99","2"]] : [], observed)
      assert_equal D::ERRORS.include?(result), data["fields"].any? { |f| f[:value]=="silver" }
    end
  end

  def test_cd_is_a_separate_result_and_has_no_host_or_raw_log
    assert_equal "시연 서버 배포 · 실패", D.cd(REPO,SHA,"failure")["embeds"][0]["title"]
    assert_equal "https://github.com/team/project/commit/#{SHA}", D.cd(REPO,SHA,"success")["embeds"][0]["url"]
    assert_raises(D::Error) { D.cd(REPO,"invalid","success") }
    assert_raises(D::Error) { D.cd(REPO,SHA,"pending") }
  end

  def test_sender_waits_for_receipt_and_handles_bounded_rate_limits
    calls, waits = [], []
    queue = [RESPONSE.new("429", {}, '{"retry_after":0.25}'), RESPONSE.new("200", {}, "{}")]
    payload = D.cd(REPO,SHA,"success")
    D.deliver(URL, payload, ->(u,r) { calls << [u,r]; queue.shift }, ->(s){ waits << s })
    assert_equal 2, calls.length
    assert_equal [0.25], waits
    assert_equal "wait=true", calls[0][0].query
    assert_equal JSON.parse(JSON.generate(payload)), JSON.parse(calls[0][1].body)
    %w[302 403 500].each do |code|
      err = assert_raises(D::Error){D.deliver(URL,{},->(*){RESPONSE.new(code,{},"sensitive")})}
      assert_equal "Discord 전송 실패 (HTTP #{code})", err.message
    end
    assert_raises(D::Error){D.deliver(URL,{},->(*){RESPONSE.new("429",{"Retry-After"=>"300"},"")},->(_){flunk})}
    [URL+"/github",URL.sub("discord.com","discord.com.other"),URL+"?x=y"].each do |bad|
      assert_raises(D::Error) { D.deliver(bad,{},->(*){flunk}) }
    end
  end

  def test_publish_failure_only_for_trusted_develop_push
    e = run_event("completed","failure")
    run = e["workflow_run"]
    run["path"] = ".github/workflows/ghcr-web-pilot.yml"
    assert_nil D.event("workflow_run",e,REPO)
    run.update("event"=>"push", "head_branch"=>"develop")
    %w[success cancelled skipped].each do |result|
      run["conclusion"] = result
      assert_nil D.event("workflow_run",e,REPO)
    end
    run["conclusion"] = "failure"
    D::PUBLISH_STAGES.each do |job,label|
      jobs = lambda do |repo,id,attempt|
        assert_equal [REPO,"99","2"], [repo,id,attempt]
        job + ", internal-private"
      end
      embed = D.event("workflow_run",e,REPO,jobs)["embeds"].first
      assert_equal "운영 배포 준비 · 실패", embed["title"]
      assert_includes embed["fields"].map { |f| f[:value] }, label
      refute_includes JSON.generate(embed), "internal-private"
      assert_equal "https://github.com/team/project/actions/runs/99/attempts/2", embed["url"]
    end
    assert D.event("workflow_run",e,REPO,->(*) { nil })
    run["head_branch"] = "main"
    assert_nil D.event("workflow_run",e,REPO)
    run["head_branch"] = "develop"
    run["head_repository"]["full_name"] = "fork/project"
    assert_nil D.event("workflow_run",e,REPO)
  end

  def test_workflow_uses_trusted_code_and_does_not_follow_itself
    file = File.read(File.join(__dir__,"../workflows/discord-events.yml"))
    workflow = YAML.safe_load(file)
    triggers = workflow["on"] || workflow.fetch(true)
    refute triggers.key?("pull_request_target")
    refute triggers.key?("pull_request")
    path = File.join(__dir__, "../workflows/discord-pr-signal.yml")
    marker = YAML.safe_load(File.read(path))
    assert_equal "Discord PR signal", marker["name"]
    assert_equal({}, marker["permissions"])
    assert_equal({"pull_request"=>{"types"=>["opened"], "branches"=>["develop"]},
                  "push"=>{"branches"=>["develop"]}}, marker["on"] || marker.fetch(true))
    assert_equal [{"run"=>'echo "PR event received"'}], marker["jobs"]["signal"]["steps"]
    refute_match(/secrets|checkout|artifacts?@|uses:/, File.read(path))
    assert_equal ["completed"], triggers["workflow_run"]["types"]
    assert_equal ["Discord PR signal", "Develop local release", "GHCR web pilot"], triggers["workflow_run"]["workflows"]
    refute triggers["workflow_run"].key?("branches")
    refute_includes triggers["workflow_run"]["workflows"], workflow["name"]
    assert_equal({"contents"=>"read","actions"=>"read","pull-requests"=>"read"},workflow["permissions"])
    guard = workflow["jobs"]["notify"]["if"]
    assert_includes guard, "github.run_attempt == 1"
    assert_includes guard, "github.event.workflow_run.run_attempt == 1"
    assert_includes guard, D::SIGNAL_WORKFLOW
    assert_includes guard, "github.event.workflow_run.head_branch == 'develop'"
    assert_includes guard, "github.ref_type == 'branch'"
    assert_includes guard, "github.ref_name == 'develop'"
    steps = workflow["jobs"]["notify"]["steps"]
    assert_equal '${{ github.event.repository.default_branch }}', steps[0]["with"]["ref"]
    assert_equal false, steps[0]["with"]["persist-credentials"]
    assert_equal "ruby .github/discord-notifications/notify.rb", steps[1]["run"]
  end
end

require_relative "production"

class ProductionNoticeTest < Minitest::Test
  P = ProductionNotice
  REV = "b" * 40

  def setup
    @app = {"status"=>{"sync"=>{"status"=>"Synced","revision"=>REV}, "health"=>{"status"=>"Healthy"},
      "operationState"=>{"phase"=>"Succeeded","startedAt"=>"2026-12-18T09:00:00Z","finishedAt"=>"2026-12-18T09:02:07Z",
                         "syncResult"=>{"revision"=>REV}}}}
    digest = "sha256:" + "c"*64
    @web, @worker = %w[web worker].map do |name|
      {"metadata"=>{"generation"=>2, "annotations"=>{"delivery.vip/commit"=>"a"*40,"delivery.vip/pr"=>"298",
        "delivery.vip/amd64"=>digest,"delivery.vip/run"=>"123","delivery.vip/ci"=>"77","delivery.vip/attempt"=>"1"}},
       "spec"=>{"replicas"=>1,"template"=>{"spec"=>{"containers"=>[{"name"=>name,"image"=>P::IMAGE+digest}]}}},
       "status"=>{"observedGeneration"=>2,"updatedReplicas"=>1,"replicas"=>1,"readyReplicas"=>1,"availableReplicas"=>1}}
    end
  end

  def test_verified_release_includes_paired_details
    e = P.payload(@app, @web, @worker)["embeds"].first
    assert_equal "운영 서버 배포 완료", e["title"]
    assert_equal DiscordNotice::COLORS[:good], e["color"]
    assert e["fields"].all? { |f| f[:inline] }
    assert_includes e["url"], "/actions/runs/123/attempts/1"
    fields = e["fields"].map { |f| f[:value] }
    ["#298", "12/18 18:02:07", "2분 7초", "Synced · Healthy"].each { |v| assert_includes fields, v }
  end

  def test_waits_for_the_later_worker_completion_time
    @worker["status"]["conditions"] = [{"type"=>"Progressing","reason"=>"NewReplicaSetAvailable",
                                       "lastUpdateTime"=>"2026-12-18T09:03:05Z"}]
    fields = P.payload(@app,@web,@worker)["embeds"][0]["fields"]
    assert_includes fields.map { |f| f[:value] }, "3분 5초"
  end

  def test_no_early_or_mixed_revision_notice
    [ [@app["status"]["health"],"status","Progressing"], [@app["status"]["sync"],"status","OutOfSync"],
      [@app["status"]["sync"],"revision","d"*40], [@app["status"]["operationState"],"phase","Failed"],
      [@web["status"],"observedGeneration",1], [@worker["status"],"availableReplicas",0],
      [@web["status"],"replicas",2], [@worker["metadata"]["annotations"],"delivery.vip/commit","e"*40],
      [@worker.dig("spec","template","spec","containers",0),"image","wrong"] ].each do |obj,key,value|
      old = obj[key]
      obj[key] = value
      assert_nil P.payload(@app,@web,@worker)
      obj[key] = old
    end
  end

  def test_bootstrap_and_duplicate_suppression_and_retry
    state = {"metadata"=>{"resourceVersion"=>"3"}}
    objects = {P::APP=>@app,P::DEPLOY+"web"=>@web,P::DEPLOY+"vip-aws-softening"=>@worker,P::STATE=>state}
    reads = lambda do |path, patch=nil|
      objects.fetch(path).merge!(patch || {})
    end
    previous = ENV["DISCORD_CICD_WEBHOOK_URL"]
    ENV["DISCORD_CICD_WEBHOOK_URL"] = "fixture"
    sent = 0
    P.stub(:kube, reads) do
      DiscordNotice.stub(:deliver, ->(*) { flunk }) { 2.times { P.check } }
      assert_equal REV, state.dig("data","revision")
      state["data"]["revision"] = "a"*40
      DiscordNotice.stub(:deliver, ->(*) { raise DiscordNotice::Error }) do
        assert_raises(DiscordNotice::Error) { P.check }
      end
      assert_equal "a"*40, state.dig("data","revision")
      DiscordNotice.stub(:deliver, ->(*) { sent += 1 }) { 2.times { P.check } }
      assert_equal 1, sent
    end
  ensure
    ENV["DISCORD_CICD_WEBHOOK_URL"] = previous
  end

  def with_monitor
    state = {"metadata"=>{"resourceVersion"=>"3"},"data"=>{"revision"=>REV}}
    records = {P::APP=>@app, P::DEPLOY+"web"=>@web, P::DEPLOY+"vip-aws-softening"=>@worker, P::STATE=>state}
    sent = []
    kube = lambda do |path, patch=nil|
      if patch
        assert_equal P::STATE, path
        assert_equal "3", patch.dig("metadata","resourceVersion")
        state["data"].merge!(patch["data"]).delete_if { |_,v| v.nil? }
      end
      records.fetch(path)
    end
    old = ENV["DISCORD_CICD_WEBHOOK_URL"]
    ENV["DISCORD_CICD_WEBHOOK_URL"] = "fixture"
    P.stub(:kube,kube) do
      DiscordNotice.stub(:deliver, lambda do |_,card|
        raise DiscordNotice::Error if @delivery_error
        sent << card.fetch("embeds").first
      end) do
        yield sent, state["data"], records
      end
    end
  ensure
    ENV["DISCORD_CICD_WEBHOOK_URL"] = old
  end

  def test_diagnostic_reader_has_no_log_secret_or_write_permissions
    manifest = File.expand_path("../../src/infra/web-delivery/discord.yaml", __dir__)
    docs = YAML.load_stream(File.read(manifest)).select { |doc| doc.dig("metadata","namespace") == "vip-db-release" }
    role, binding = docs.sort_by { |doc| doc["kind"] }
    assert_equal 2, docs.size
    assert_equal [
      {"apiGroups"=>["batch"],"resources"=>["jobs"],"resourceNames"=>["vip-schema-web"],"verbs"=>["get"]},
      {"apiGroups"=>[""],"resources"=>["pods"],"verbs"=>["list"]}
    ], role.fetch("rules")
    assert_equal role.dig("metadata","name"), binding.dig("roleRef","name")
    assert_equal [{"kind"=>"ServiceAccount","name"=>"vip-discord","namespace"=>"voc-live"}], binding.fetch("subjects")
  end

  def preflight_failure(records)
    op = @app["status"]["operationState"]
    op["phase"] = "Failed"
    op["syncResult"]["resources"] = [{"kind"=>"Job", "name"=>"vip-schema-web", "namespace"=>"vip-db-release",
                                    "hookType"=>"PreSync", "hookPhase"=>"Failed", "message"=>"private-details"}]
    uid = "a89cf226-1111-4320-a11b-aac04e1d80f9"
    records[P::WEB_HOOK] = {"metadata"=>{"uid"=>uid,"creationTimestamp"=>"2026-12-18T09:00:30Z"},
                            "status"=>{"conditions"=>[{"type"=>"Failed","status"=>"True"}]}}
    message = JSON.generate("vip_preflight"=>[
      ["V0010","public.permission","INSERT (code,name)"], ["V0010","public.permission","SELECT (code)"],
      ["V0011","voc.agent_step","OWNER"], ["V0011","voc.agent_step","private-details"],
      ["V0011","https://private-details","OWNER"], ["@everyone","public.ticket","OWNER"]
    ])
    result = {"exitCode"=>1, "message"=>message, "finishedAt"=>"2026-12-18T09:02:00Z"}
    pod = {"metadata"=>{"creationTimestamp"=>"2026-12-18T09:00:40Z","ownerReferences"=>[{"controller"=>true,"kind"=>"Job","uid"=>uid}]},
           "status"=>{"initContainerStatuses"=>[{"name"=>"preflight","state"=>{"terminated"=>result}}]}}
    records[P::WEB_PODS + uid] = {"items"=>[pod]}
    pod
  end

  def test_presync_permissions_are_scoped_sanitized_and_delivered_once
    with_monitor do |sent,data,records|
      preflight_failure(records)
      3.times { P.check }
      assert_equal 1, sent.size
      values = sent.first["fields"].map { |field| field[:value] }.join(" ")
      ["Argo CD PreSync","V0010 public.permission","INSERT (code,name)","SELECT (code)","V0011","OWNER"].each do |part|
        assert_includes values, part
      end
      refute_match(/private-details|everyone|#298/,JSON.generate(sent))
      refute_includes JSON.generate(data), "permission"
    end
  end

  def test_presync_missing_or_stale_diagnostics_still_send_generic_failure
    [
      ->(r,_) { r.delete(P::WEB_HOOK) },
      ->(r,_) { r[P::WEB_HOOK]["metadata"]["creationTimestamp"] = "2026-12-18T08:59:59Z" },
      ->(_,p) { p["metadata"]["ownerReferences"].first["uid"] = "other-job" },
      ->(_,p) { p["status"]["initContainerStatuses"].first["name"] = "other" },
      ->(_,p) { p["status"]["initContainerStatuses"].first["state"]["terminated"]["message"] = "private-details" }
    ].each do |change|
      with_monitor do |sent,_,records|
        change.call(records,preflight_failure(records))
        2.times { P.check }
        assert_equal 1, sent.size
        assert_includes JSON.generate(sent), "Argo CD PreSync"
        refute_match(/private-details|V0010/,JSON.generate(sent))
      end
    end
  end

  def test_old_privilege_failure_is_not_used_for_a_later_migration_failure
    with_monitor do |sent,_,records|
      latest = Marshal.load(Marshal.dump(preflight_failure(records)))
      latest["metadata"]["creationTimestamp"] = "2026-12-18T09:02:01Z"
      latest["status"]["initContainerStatuses"].first["state"]["terminated"]["exitCode"] = 0
      records.values.last["items"] << latest
      P.check
      assert_includes JSON.generate(sent), "Argo CD PreSync"
      refute_includes JSON.generate(sent), "V0010"
    end
  end

  def test_failed_hook_during_an_ongoing_retry_is_silent
    with_monitor do |sent,_,records|
      preflight_failure(records)
      @app["status"]["operationState"]["phase"] = "Running"
      P.check
      assert_empty sent
    end
  end

  def test_failed_operation_once_per_attempt_and_recovery_same_revision
    with_monitor do |sent, data, _|
      op = @app["status"]["operationState"]
      op.update("phase"=>"Failed","message"=>"private-details @everyone")
      3.times { P.check }
      assert_equal ["운영 서버 배포 실패"], sent.map { |e| e["title"] }
      refute_includes JSON.generate(sent), "private-details"
      assert_equal REV, data["revision"]
      op.update("phase"=>"Error","startedAt"=>"2026-12-18T09:01:00Z")
      2.times { P.check }
      assert_equal 2, sent.size
      op["phase"] = "Succeeded"
      2.times { P.check }
      assert_equal "운영 서버 배포 복구", sent.last["title"]
      assert_equal 3, sent.size
      assert_equal({"revision"=>REV}, data)
    end
  end

  def test_degraded_with_no_operation_and_failed_delivery
    with_monitor do |sent, data, _|
      @app["status"].delete("operationState")
      @app["status"]["health"]["status"] = "Degraded"
      @delivery_error = true
      assert_raises(DiscordNotice::Error) { P.check }
      @delivery_error = false
      refute data["alert"]
      2.times { P.check }
      assert_equal 1, sent.size
      assert_equal "https://github.com/#{P::REPO}/commit/#{REV}", sent.first["url"]
    end
  end

  def test_delayed_sync_does_not_attribute_previous_failure_to_new_revision
    with_monitor do |sent, data, _|
      @app["status"]["sync"].update("revision"=>"e"*40,"status"=>"OutOfSync")
      op = @app["status"]["operationState"]
      op["phase"] = "Failed"
      [0,899,900,940].each { |t| P.check(Time.at(t)) }
      assert_equal ["운영 서버 배포 지연"], sent.map { |e| e["title"] }
      assert_equal REV, data["revision"]
      op["syncResult"]["revision"] = "e"*40
      2.times { P.check(Time.at(960)) }
      assert_equal "운영 서버 배포 실패", sent.last["title"]
      assert_equal 2, sent.size
    end
  end

  def test_healthy_sync_with_unready_worker_and_recovery
    with_monitor do |sent, data, _|
      data["revision"] = "c"*40
      @worker["status"]["readyReplicas"] = 0
      P.check(Time.at(0))
      P.check(Time.at(899))
      assert_empty sent
      P.check(Time.at(900))
      assert_equal "운영 서버 배포 지연", sent.first["title"]
      @worker["status"]["readyReplicas"] = 1
      2.times { P.check }
      assert_equal ["운영 서버 배포 지연","운영 서버 배포 복구"], sent.map { |e| e["title"] }
    end
  end

  def test_unresolved_comparison_error_has_safe_fallback
    with_monitor do |sent, _, _|
      @app["status"].delete("operationState")
      @app["status"]["sync"].delete("revision")
      @app["status"]["conditions"] = [{"type"=>"ComparisonError","message"=>"private-details"}]
      2.times { P.check }
      assert_equal 1, sent.size
      assert_equal "https://github.com/#{P::REPO}/tree/gitops-web-production", sent.first["url"]
      refute_includes JSON.generate(sent), "private-details"
    end
  end

  def test_brief_delay_silent_and_missing_deployment_times_out
    with_monitor do |sent, data, records|
      @app["status"]["health"]["status"] = "Progressing"
      P.check(Time.at(0))
      @app["status"]["health"]["status"] = "Healthy"
      P.check(Time.at(20))
      assert_empty sent
      refute data["pending"]
      data["revision"] = "c"*40
      records[P::DEPLOY+"web"] = {}
      [30,930,990].each { |n| P.check(Time.at(n)) }
      assert_equal ["운영 서버 배포 지연"], sent.map { |e| e["title"] }
    end
  end
end
