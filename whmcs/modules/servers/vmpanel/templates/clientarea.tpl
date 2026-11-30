{* VMPanel — área de cliente de WHMCS *}
<div class="vmpanel">
  <div class="row">
    <div class="col-sm-6">
      <h4>{$vm.hostname|escape}</h4>
      <p>
        {if $status eq 'running'}<span class="label label-success">Encendido</span>
        {elseif $status eq 'stopped'}<span class="label label-default">Apagado</span>
        {elseif $status eq 'suspended'}<span class="label label-danger">Suspendido</span>
        {else}<span class="label label-warning">{$status|escape}</span>{/if}
        {if $vm.rescue}<span class="label label-danger">Modo rescate</span>{/if}
      </p>
      <table class="table table-condensed">
        <tr><td>IPv4</td><td><code>{$vm.ipv4|default:'—'|escape}</code></td></tr>
        {if $vm.ipv6}<tr><td>IPv6</td><td><code>{$vm.ipv6|escape}</code></td></tr>{/if}
        <tr><td>Sistema</td><td>{$vm.os|default:'—'|escape}</td></tr>
        <tr><td>Recursos</td><td>{$vm.vcpus} vCPU · {$vm.ram_mb} MB RAM · {$vm.disk_gb} GB disco</td></tr>
        <tr><td>Usuario SSH</td><td><code>root</code></td></tr>
      </table>
    </div>
    <div class="col-sm-6">
      {if $trafficUsedGb !== null}
        <h5>Tráfico de este mes</h5>
        <p><strong>{$trafficUsedGb} GB</strong>{if $trafficLimitGb} de {$trafficLimitGb} GB{/if}</p>
        {if $trafficPercent !== null}
          <div class="progress">
            <div class="progress-bar {if $trafficPercent >= 100}progress-bar-danger{elseif $trafficPercent >= 80}progress-bar-warning{/if}"
                 style="width: {if $trafficPercent > 100}100{else}{$trafficPercent}{/if}%">{$trafficPercent}%</div>
          </div>
        {/if}
      {/if}
      <p class="text-muted">Consola VNC, reinstalación, snapshots, backups, ISOs y modo rescate:</p>
      <a class="btn btn-primary" href="clientarea.php?action=productdetails&amp;id={$serviceid}&amp;dosinglesignon=1" target="_blank">
        Abrir en el panel
      </a>
    </div>
  </div>
</div>
