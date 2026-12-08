################################################################################
#
# k230_ai_inference
#
################################################################################

K230_AI_INFERENCE_VERSION = 1.0
K230_AI_INFERENCE_SITE = $(K230_AI_INFERENCE_PKGDIR)
K230_AI_INFERENCE_SITE_METHOD = local
K230_AI_INFERENCE_DEPENDENCIES = gsl-lite libmmz libnncase
K230_AI_INFERENCE_INSTALL_STAGING = YES
K230_AI_INFERENCE_INSTALL_TARGET = NO

$(eval $(cmake-package))
