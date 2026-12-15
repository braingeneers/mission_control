<#import "template.ftl" as layout>
<#import "user-profile-commons.ftl" as fields>
<@layout.registrationLayout displayMessage=messagesPerField.exists('global') displayRequiredFields=true; section>
  <#if section == "header">
    <span class="braingeneers-profile-heading">
      <img src="${url.resourcesPath}/img/braingeneers-logo.png" alt="Braingeneers" width="738" height="491">
      <span>${msg("braingeneersProfileTitle")}</span>
    </span>
  <#elseif section == "form">
    <p id="braingeneers-profile-instructions" class="braingeneers-profile-instructions">${msg("braingeneersProfileInstructions")}</p>
    <form id="kc-idp-review-profile-form" class="${properties.kcFormClass!}" action="${url.loginAction}" method="post" aria-describedby="braingeneers-profile-instructions">
      <@fields.userProfileFormFields/>
      <div class="${properties.kcFormGroupClass!}">
        <button class="${properties.kcButtonPrimaryClass!} ${properties.kcButtonBlockClass!}" type="submit">${msg("doContinue")}</button>
      </div>
    </form>
  </#if>
</@layout.registrationLayout>
