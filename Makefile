SHELL=/bin/bash
.DEFAULT_GOAL := all
BR_NAME = buildroot-2025.02.1
BR_SRC_DIR = output/$(BR_NAME)
BR_OVERLAY_DIR = buildroot-overlay

preview_goals := preview-ubuntu preview-windows preview-release
host_only_goals := $(and $(MAKECMDGOALS),$(if $(filter-out toolchain_and_depend $(preview_goals),$(MAKECMDGOALS)),,yes))

export FORCE_UNSAFE_CONFIGURE := 1

ifeq ($(host_only_goals),)
export BR2_PRIMARY_SITE ?= $(shell \
	if curl --output /dev/null --silent --head --fail https://ai.b-bug.org/k230/downloads/dl ;then  \
	echo "https://ai.b-bug.org/k230/downloads/dl";\
	else \
	echo "https://download.kendryte.com/k230/downloads/dl";\
	fi ;)
endif


camera_defconfigs := k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig \
                     k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig
retired_camera_defconfigs := $(patsubst k230_%,k230_canmv_%,$(camera_defconfigs))

define check_camera_defconfig
$(foreach profile,$(filter $(retired_camera_defconfigs),$(1)),\
  $(error USB camera defconfig '$(profile)' was renamed. Run make CONF=$(patsubst k230_canmv_%,k230_%,$(profile))))
endef

# Host-only goals do not need board selection or persistent configuration.
ifneq ($(host_only_goals),)
CONF ?= k230_canmv_defconfig
else
$(call check_camera_defconfig,$(MAKECMDGOALS))
ifeq ("$(origin CONF)", "command line")
$(call check_camera_defconfig,$(CONF))
$(shell echo CONF=$(CONF)>.last_conf;)
include .last_conf
else
$(shell [ -f .last_conf ] || ( echo CONF=k230_canmv_defconfig>.last_conf;) )
include .last_conf
# A standalone camera defconfig target selects and configures its own profile.
ifeq ($(and $(filter $(camera_defconfigs),$(MAKECMDGOALS)),$(filter 1,$(words $(MAKECMDGOALS)))),)
$(call check_camera_defconfig,$(CONF))
endif
endif
endif
BRW_BUILD_DIR = $(CURDIR)/output/$(CONF)


.PHONY: all buildroot  debian ubuntu openouler  ruyi  debian_rootfs ubuntu_rootfs
all :  buildroot

debian ubuntu openouler debian_rootfs ubuntu_rootfs : sync
	@$(BR_SRC_DIR)/board/canaan/k230-soc/distribution/distribution.sh  $@  $(BRW_BUILD_DIR)

ddr_test_img_% :sync buildroot ###128/512/1024/2048
	@echo "build ddr test img ,ddr size: $*"
	@tools/ddr_test_img.sh  $*

buildroot: $(BRW_BUILD_DIR)/.config
	make -C $(BRW_BUILD_DIR) all   BR2_PRIMARY_SITE=$(BR2_PRIMARY_SITE)

.PHONY:dl
dl:   $(BRW_BUILD_DIR)/.config
	echo "download all source"
	make -C $(BRW_BUILD_DIR) source BR2_PRIMARY_SITE=$(BR2_PRIMARY_SITE)

.PHONY:toolchain_and_depend
toolchain_and_depend:
	@tools/install_toolchain_and_depend.sh

export PREVIEW_FFMPEG_SOURCE ?= dl/ffmpeg/ffmpeg-4.4.4.tar.xz
export PREVIEW_LINUX_PYTHON ?= .venv-host-preview/bin/python
export PREVIEW_OUTPUT ?= output/host-preview
export PREVIEW_LINUX_NOTICES PREVIEW_WINDOWS_PYTHON PREVIEW_WINDOWS_NOTICES PREVIEW_WINE9_COMPAT

.PHONY: $(preview_goals)
preview-ubuntu:
	@bash tools/host-packaging/build-preview-ubuntu.sh

preview-windows:
	@bash tools/host-packaging/build-preview-windows.sh

preview-release: preview-ubuntu preview-windows
	@"$$PREVIEW_LINUX_PYTHON" tools/host-packaging/preview-checksums.py

ifneq ($(filter preview-release,$(MAKECMDGOALS)),)
# Clear the previous manifest before either build, including under make -j.
.PHONY: preview-clear-checksums
preview-ubuntu preview-windows: | preview-clear-checksums
preview-clear-checksums:
	@rm -f -- "$${PREVIEW_OUTPUT:?Set PREVIEW_OUTPUT}/SHA256SUMS"
endif

.PHONY:help
help:sync
	@echo "sdk build usage:"
	@echo "   make CONF=k230_canmv_defconfig  -build k230 linux sdk user k230_canmv_defconfig config "
	@[ -d $(BR_SRC_DIR) ] && echo "buildroot usage:" || exit 0
	@[ -d $(BR_SRC_DIR) ] && make --no-print-directory -C $(BR_SRC_DIR)  help  || exit 0
	@echo "often use command example:"
	@echo "    make uboot-rebuild  #rebuild uboot"
	@echo "    make uboot-dirclean #uboot clean"
	@echo "    make linux-rebuild  #rebuild linux"
	@echo "    make linux-dirclean #linux clean"
	@echo "    make toolchain_and_depend #install toolchain and depend package"
	@echo "    make ddr_test_img_128 #build ddr 128MB test img,128 can be 512/1024/2048/128"
	@echo "    make list_def      #show support config,and current use config"
	@echo ""
	@echo "dcoker build and run example:"
	@echo "    docker  build   -f tools/docker/Dockerfile  -t wjx/d tools/docker "
	@echo '    docker run -it --rm  -h k230  -e uid=$$(id -u) -e gid=$$(id -g) -e user=$${USER} -v $$HOME:$$HOME  -v /opt/toolchain:/opt/toolchain -w $$(pwd) wjx/d:latest '
	@echo ""
	@echo "sdk build usage example:"
	@echo "    make CONF=k230_canmv_defconfig   "
	@echo "          #note:k230_canmv_defconfig need replace,  BR2_JLEVEL=1"
	@echo ""
	@echo ""

.PHONY:list_def list-def
list-def list_def:
	@echo "current config:"
	@echo "	$$(cat .last_conf | cut -d = -f2)"
	@echo "Available all configs and board note:"
	@echo "	k230_canmv_defconfig                  --canmv 1.0/1.1 board"
	@echo "	k230_canmv_v3_defconfig               --canmv v3 board"
	@echo "	k230_canmv_01studio_defconfig         --01studio board"
	@echo "	k230_canmv_dongshanpi_defconfig       --dongshanpi board"
	@echo "	k230_canmv_lckfb_defconfig            --lushanpi ,jialichuang board"
	@echo "	BPI-CanMV-K230D-Zero_defconfig        --bananapi k230d"
	@echo "	k230d_canmv_ilp32_defconfig           --k230d canmv new32 board,plct use"
	@echo "	k230d_canmv_defconfig                 --k230d canmv zero board"
	@echo "	BPI-CanMV-K230D-Zero_ilp32_defconfig  --plct use,new 32 board"
	@echo "	k230_evb_defconfig                    --k230 evb board"
	@echo "	k230_canmv_gt6700_defconfig           --gt6700 board"
	@echo "	k230_canmv_01studio_emmc_defconfig    --01studio emmc board"
	@echo "	k230_EC2K230K1AI_MCM5M30M12F3_uvc_defconfig --EC2K230K1AI + MCM5M30M12F3 USB camera"
	@echo "	k230_EC2K230K1AI_MCM2M60M12F2_uvc_defconfig --EC2K230K1AI + MCM2M60M12F2 USB camera"
	@echo ""




.PHONY:sync
sync:
	make -f tools/sync.mk sync BR_SRC_DIR=$(BR_SRC_DIR) BR_OVERLAY_DIR=$(BR_OVERLAY_DIR) BR_NAME=$(BR_NAME) \
		RETIRED_DEFCONFIGS="$(retired_camera_defconfigs)"

this-makefile := $(lastword $(MAKEFILE_LIST))  all dl help  savedefconfig  sync  %_defconfig  \
				 debian ubuntu openouler  debian_rootfs ubuntu_rootfs list_def list-def  toolchain_and_depend buildroot ddr_test_img_% $(preview_goals)
$(filter-out $(this-makefile) , $(MAKECMDGOALS)):	$(BRW_BUILD_DIR)/.config
	[ -d $(BRW_BUILD_DIR) ] && make -C $(BRW_BUILD_DIR) $@ BR2_PRIMARY_SITE=$(BR2_PRIMARY_SITE)
	@( if [ $@ = linux-savedefconfig ];then \
		lr="$$(make printvars VARS='LINUX_DIR' | grep LINUX_DIR  | cut -d= -f2 )";\
		cp $${lr}/defconfig  linux_defconfig ; \
	fi )


%_defconfig:  sync
	echo CONF=$@ >.last_conf
	make -C $(BR_SRC_DIR) $@  O=$(CURDIR)/output/$@

savedefconfig:  $(BRW_BUILD_DIR)/.config
	make -C $(BRW_BUILD_DIR) $@
	cp $(BR_SRC_DIR)/configs/$(CONF) $(BR_OVERLAY_DIR)/configs/

$(BRW_BUILD_DIR)/.config: sync
	mkdir -p $(BRW_BUILD_DIR)/images/deb
ifeq ("$(origin CONF)", "command line")
	make -C $(BR_SRC_DIR) $(CONF) O=$(BRW_BUILD_DIR)
	touch $@
else
	[ -e "$@" ] || ( make -C $(BR_SRC_DIR) $(CONF) O=$(BRW_BUILD_DIR) ;touch $@; )
endif

#echo LINUX_OVERRIDE_SRCDIR=/home/wangjianxin/t/linux-xuantie-kernel >output/k230d_canmv_64kernel_32rootfs_defconfig/local.mk
